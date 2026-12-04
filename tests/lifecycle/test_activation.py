import json
import os
import shutil
import stat
import time
from pathlib import Path

from tests.support import EMPTY_LOCK, SkillsetTestCase


class ActivationTests(SkillsetTestCase):
    def test_create_empty_set_without_changing_active_set(self):
        initialized = self.run_cli_in_process("init", "default")
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        active_before = os.readlink(self.root / "active")

        result = self.run_cli_in_process("create", "experiment")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_empty_set(self.root, "experiment")
        self.assertEqual(os.readlink(self.root / "active"), active_before)

    def test_manual_skillset_creation_activation_and_display(self):
        self.initialize()

        created = self.run_cli_in_process("create", "--manual", "personal")
        self.assertEqual(created.returncode, 0, created.stderr)
        personal = self.root / "skillsets" / "personal"
        self.assertTrue((personal / "skills").is_dir())
        self.assertTrue((personal / ".skillset-manual").is_file())
        self.assertEqual((personal / ".skillset-manual").stat().st_size, 0)
        self.assertFalse(os.path.lexists(personal / ".skill-lock.json"))
        self.assertEqual(
            self.run_cli_in_process("list").stdout, "* default\npersonal [m]\n"
        )
        verbose = self.run_cli_in_process("list", "--verbose")
        self.assertEqual(verbose.returncode, 0, verbose.stderr)
        verbose_lines = verbose.stdout.splitlines()
        self.assertIn("personal [m]", verbose.stdout)
        self.assertEqual(
            {line.index("|") for line in verbose_lines if "|" in line},
            {verbose_lines[0].index("|")},
        )
        self.assertEqual(
            self.run_cli_in_process("show", "personal").stdout,
            "Manual skillset [m]: no upstream lock metadata.\nNo skills installed.\n",
        )

        activated = self.run_cli_in_process("use", "personal")
        self.assertEqual(activated.returncode, 0, activated.stderr)
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/personal")
        self.assertEqual(
            os.readlink(self.root / ".skill-lock.json"),
            "../.skillset-manual-empty-lock.json",
        )
        sentinel = self.home / ".skillset-manual-empty-lock.json"
        self.assertEqual(json.loads(sentinel.read_text(encoding="utf-8")), EMPTY_LOCK)
        self.assertEqual(stat.S_IMODE(sentinel.stat().st_mode), 0o444)
        self.assertEqual(
            self.run_cli_in_process("list").stdout, "default\n* personal [m]\n"
        )
        tty = self.run_cli_tty("list")
        self.assertEqual(tty.returncode, 0, tty.stderr)
        self.assertIn("\x1b[33m[m]\x1b[0m", tty.stdout)

        self._check_manual_sentinel_recovery_and_option_conflicts(sentinel)

    def _check_manual_sentinel_recovery_and_option_conflicts(self, sentinel):
        sentinel.chmod(0o644)
        sentinel.unlink()
        recreated = self.run_cli_in_process("use", "personal")
        self.assertEqual(recreated.returncode, 0, recreated.stderr)
        self.assertEqual(stat.S_IMODE(sentinel.stat().st_mode), 0o444)

        sentinel.chmod(0o644)
        sentinel.unlink()
        repaired = self.run_cli("doctor", "--fix", input_text="yes\n")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertEqual(stat.S_IMODE(sentinel.stat().st_mode), 0o444)
        mutually_exclusive = self.run_cli_in_process(
            "create", "--manual", "--from", "default", "invalid"
        )
        self.assertEqual(mutually_exclusive.returncode, 2)

    def test_manual_sentinel_accepts_nonwritable_modes_and_refuses_writable_mode(self):
        self.initialize()
        self.assertEqual(
            self.run_cli_in_process("create", "--manual", "personal").returncode, 0
        )
        self.assertEqual(self.run_cli_in_process("use", "personal").returncode, 0)
        sentinel = self.home / ".skillset-manual-empty-lock.json"
        sentinel.chmod(0o400)
        accepted = self.run_cli_in_process("list")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(accepted.stdout, "default\n* personal [m]\n")
        sentinel.chmod(0o644)
        rejected = self.run_cli_in_process("list")
        self.assert_refused(rejected)
        self.assertIn("manual empty-lock sentinel must be read-only", rejected.stderr)

    def test_manual_classification_rejects_marker_and_lock_misconfigurations(self):
        cases = ("unmarked", "both", "nonempty-marker", "symlink-marker")
        for index, case in enumerate(cases):
            with self.subTest(case=case):
                home = self.new_home(f"manual-classification-{index}")
                root = self.make_managed_layout(home)
                target = root / "skillsets" / "broken"
                (target / "skills").mkdir(parents=True)
                if case == "both":
                    (target / ".skillset-manual").touch()
                    self.write_lock(target / ".skill-lock.json")
                elif case == "nonempty-marker":
                    (target / ".skillset-manual").write_text(
                        "not empty", encoding="utf-8"
                    )
                elif case == "symlink-marker":
                    external = home / "marker"
                    external.touch()
                    (target / ".skillset-manual").symlink_to(external)

                result = self.run_cli_in_process("use", "broken", home=home)
                self.assert_refused(result)
                self.assertEqual(os.readlink(root / "active"), "skillsets/default")

    def test_manual_clone_preserves_mode_and_lock_aware_delegation_refuses_before_npx(
        self,
    ):
        self.initialize()
        self.assertEqual(self.run_cli("create", "--manual", "personal").returncode, 0)
        source = self.root / "skillsets" / "personal"
        (source / "skills" / "handwritten").mkdir()
        cloned = self.run_cli("create", "copy", "--from", "personal")
        self.assertEqual(cloned.returncode, 0, cloned.stderr)
        copy = self.root / "skillsets" / "copy"
        self.assertTrue((copy / ".skillset-manual").is_file())
        self.assertFalse(os.path.lexists(copy / ".skill-lock.json"))
        self.assertTrue((copy / "skills" / "handwritten").is_dir())

        self.assertEqual(self.run_cli("use", "personal").returncode, 0)
        environment, record = self.fake_npx_environment()
        refused = self.run_cli("skills", "update", extra_environment=environment)
        self.assert_refused(refused)
        self.assertIn("manually managed", refused.stderr)
        self.assertFalse(record.exists())
        passed = self.run_cli(
            "skills", "find", "handwritten", extra_environment=environment
        )
        self.assertEqual(passed.returncode, 0, passed.stderr)
        self.assert_fake_argv(record, ["skills", "find", "handwritten"])

    def test_create_from_clones_complete_state_exactly(self):
        self.initialize()
        source = self.root / "skillsets" / "default"
        skill = source / "skills" / "alpha"
        skill.mkdir()
        executable = skill / "tool"
        executable.write_bytes(b"#!/bin/sh\nexit 0\n")
        executable.chmod(0o751)
        (skill / "tool-link").symlink_to("tool")
        lock_bytes = b'{"version":3,"skills":{},"dismissed":{}}\n'
        (source / ".skill-lock.json").write_bytes(lock_bytes)

        result = self.run_cli_in_process("create", "clone", "--from", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        clone = self.root / "skillsets" / "clone"
        self.assertEqual(
            (clone / "skills" / "alpha" / "tool").read_bytes(), executable.read_bytes()
        )
        self.assertEqual(
            stat.S_IMODE((clone / "skills" / "alpha" / "tool").stat().st_mode), 0o751
        )
        self.assertTrue((clone / "skills" / "alpha" / "tool-link").is_symlink())
        self.assertEqual(os.readlink(clone / "skills" / "alpha" / "tool-link"), "tool")
        self.assertEqual((clone / ".skill-lock.json").read_bytes(), lock_bytes)
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/default")

    def test_create_use_activates_with_options_before_and_after_name(self):
        cases = (
            ("empty-after", ("create", "empty-after", "--use"), False),
            ("empty-before", ("create", "--use", "empty-before"), False),
            (
                "clone-after",
                ("create", "clone-after", "--from", "default", "--use"),
                True,
            ),
            (
                "clone-before",
                ("create", "--use", "--from", "default", "clone-before"),
                True,
            ),
            ("clone-short", ("create", "clone-short", "-f", "default", "--use"), True),
        )
        for index, (name, arguments, cloned) in enumerate(cases):
            home = self.new_home(f"create-use-{index}")
            root = self.make_managed_layout(home)
            source = root / "skillsets" / "default"
            (source / "skills" / "source-marker").write_bytes(b"source payload")
            lock_bytes = b'{"version":3,"skills":{},"dismissed":{}}\n'
            (source / ".skill-lock.json").write_bytes(lock_bytes)
            result = self.run_cli_in_process(*arguments, home=home)
            with self.subTest(arguments=arguments):
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_aliases(root, name)
                target = root / "skillsets" / name
                if cloned:
                    self.assertEqual(
                        (target / "skills" / "source-marker").read_bytes(),
                        b"source payload",
                    )
                    self.assertEqual(
                        (target / ".skill-lock.json").read_bytes(), lock_bytes
                    )
                else:
                    self.assert_empty_set(root, name)

    def test_create_use_creation_failure_does_not_change_active_set(self):
        self.initialize()
        occupied = self.make_set(self.root, "occupied")
        marker = occupied / "skills" / "keep"
        marker.write_bytes(b"untouched")
        result = self.run_cli_in_process("create", "occupied", "--use")
        self.assert_refused(result)
        self.assertEqual(marker.read_bytes(), b"untouched")
        self.assert_aliases(self.root, "default")

    def test_create_use_activation_failure_keeps_new_set_and_previous_active(self):
        self.initialize()
        fault = self.fault_environment(f"""
            import os
            active = {str(self.root / "active")!r}
            original_replace = os.replace
            def fail_active(source, destination, *args, **kwargs):
                if os.path.abspath(os.fspath(destination)) == active:
                    raise OSError("injected activation failure")
                return original_replace(source, destination, *args, **kwargs)
            os.replace = fail_active
        """)
        stable = {
            name: os.readlink(self.root / name)
            for name in ("active", "skills", ".skill-lock.json")
        }
        result = self.run_cli("create", "experiment", "--use", extra_environment=fault)
        self.assert_refused(result)
        self.assert_empty_set(self.root, "experiment")
        self.assertEqual(
            {name: os.readlink(self.root / name) for name in stable}, stable
        )
        self.assertTrue(os.path.lexists(self.root / ".skillset-use.staging"))

    def test_create_use_post_replace_failure_preserves_committed_activation(self):
        self.initialize()
        fault = self.fault_environment(f"""
            import os
            active = {str(self.root / "active")!r}
            original_replace = os.replace
            def fail_after_active(source, destination, *args, **kwargs):
                result = original_replace(source, destination, *args, **kwargs)
                if os.path.abspath(os.fspath(destination)) == active:
                    raise OSError("injected post-replacement failure")
                return result
            os.replace = fail_after_active
        """)
        result = self.run_cli("create", "experiment", "--use", extra_environment=fault)
        self.assert_refused(result)
        self.assert_empty_set(self.root, "experiment")
        self.assert_aliases(self.root, "experiment")
        self.assertTrue(os.path.lexists(self.root / ".skillset-use.staging"))

    def test_create_help_documents_create_options(self):
        result = self.run_cli_in_process("create", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-f SOURCE", result.stdout)
        self.assertIn("--from SOURCE", result.stdout)
        self.assertIn("clone from an existing skillset", result.stdout)
        self.assertIn("--use", result.stdout)

    def test_create_refuses_regular_and_symlink_target_collisions(self):
        regular_home = self.new_home("regular-collision")
        regular_root = self.make_managed_layout(regular_home)
        regular = self.make_set(regular_root, "occupied")
        marker = regular / "skills" / "keep"
        marker.write_text("keep", encoding="utf-8")
        result = self.run_cli_in_process("create", "occupied", home=regular_home)
        self.assert_refused(result)
        self.assertEqual(marker.read_text(), "keep")

        linked_home = self.new_home("symlink-collision")
        linked_root = self.make_managed_layout(linked_home)
        external = linked_home / "external-set"
        (external / "skills").mkdir(parents=True)
        self.write_lock(external / ".skill-lock.json")
        marker = external / "skills" / "keep"
        marker.write_text("untouched", encoding="utf-8")
        (linked_root / "skillsets" / "linked").symlink_to(external)
        result = self.run_cli_in_process("create", "linked", home=linked_home)
        self.assert_refused(result)
        self.assertEqual(marker.read_text(encoding="utf-8"), "untouched")

    def test_create_from_refuses_missing_incomplete_and_symlink_sources(self):
        for index, source in enumerate(("missing", "incomplete", "linked")):
            home = self.new_home(f"invalid-source-{index}")
            root = self.make_managed_layout(home)
            if source == "incomplete":
                (root / "skillsets" / source / "skills").mkdir(parents=True)
            elif source == "linked":
                external = home / "external-source"
                (external / "skills").mkdir(parents=True)
                self.write_lock(external / ".skill-lock.json")
                (root / "skillsets" / source).symlink_to(external)
            target = f"copy-{index}"
            with self.subTest(source=source):
                result = self.run_cli_in_process(
                    "create", target, "--from", source, home=home
                )
                self.assert_refused(result)
                self.assertFalse((root / "skillsets" / target).exists())

    def test_create_and_use_refuse_before_initialization(self):
        for command, name in (("create", "new"), ("use", "new")):
            home = self.new_home(f"pre-init-{command}")
            result = self.run_cli_in_process(command, name, home=home)
            with self.subTest(command=command):
                self.assert_refused(result)
                self.assertFalse((home / ".agents" / "skillsets" / "new").exists())

    def test_create_and_use_refuse_invalid_managed_layouts(self):
        def replace_link(path, target):
            path.unlink()
            path.symlink_to(target)

        mutations = {
            "noncanonical-skills-alias": lambda root: replace_link(
                root / "skills", "skillsets/default/skills"
            ),
            "noncanonical-lock-alias": lambda root: replace_link(
                root / ".skill-lock.json", "skillsets/default/.skill-lock.json"
            ),
            "absolute-active-alias": lambda root: replace_link(
                root / "active", str(root / "skillsets" / "default")
            ),
            "missing-active-target": lambda root: replace_link(
                root / "active", "skillsets/missing"
            ),
            "missing-set-skills": lambda root: shutil.rmtree(
                root / "skillsets" / "default" / "skills"
            ),
            "malformed-set-lock": lambda root: (
                root / "skillsets" / "default" / ".skill-lock.json"
            ).write_text("not json\n", encoding="utf-8"),
        }
        for index, (label, mutate) in enumerate(mutations.items()):
            home = self.new_home(f"invalid-layout-{index}")
            root = self.make_managed_layout(home)
            mutate(root)
            for command, name in (("create", "new"), ("use", "default")):
                with self.subTest(layout=label, command=command):
                    result = self.run_cli_in_process(command, name, home=home)
                    self.assert_refused(result)
            self.assertFalse((root / "skillsets" / "new").exists())

    def test_use_refuses_missing_broken_and_symlink_targets_without_switching(self):
        names = (
            "missing",
            "linked",
            "no-skills",
            "no-lock",
            "bad-lock",
            "linked-skills",
            "linked-lock",
        )
        for index, name in enumerate(names):
            home = self.new_home(f"invalid-use-target-{index}")
            root = self.make_managed_layout(home)
            target = root / "skillsets" / name
            if name == "linked":
                external = home / "external-target"
                (external / "skills").mkdir(parents=True)
                self.write_lock(external / ".skill-lock.json")
                target.symlink_to(external)
            elif name == "no-skills":
                target.mkdir()
                self.write_lock(target / ".skill-lock.json")
            elif name == "no-lock":
                (target / "skills").mkdir(parents=True)
            elif name == "bad-lock":
                (target / "skills").mkdir(parents=True)
                self.write_lock(target / ".skill-lock.json", raw="{broken\n")
            elif name == "linked-skills":
                target.mkdir()
                (target / "skills").symlink_to(home)
                self.write_lock(target / ".skill-lock.json")
            elif name == "linked-lock":
                (target / "skills").mkdir(parents=True)
                (target / ".skill-lock.json").symlink_to(
                    root / "skillsets" / "default" / ".skill-lock.json"
                )
            with self.subTest(name=name):
                result = self.run_cli_in_process("use", name, home=home)
                self.assert_refused(result)
                self.assertEqual(os.readlink(root / "active"), "skillsets/default")

    def test_use_atomically_changes_only_active_alias(self):
        self.initialize()
        self.run_cli_in_process("create", "experiment")
        stable = {
            name: ((self.root / name).lstat().st_ino, os.readlink(self.root / name))
            for name in ("skills", ".skill-lock.json")
        }

        first = self.run_cli_in_process("use", "experiment")
        second = self.run_cli_in_process("use", "default")

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(os.readlink(self.root / "active"), "skillsets/default")
        for name, identity in stable.items():
            self.assertEqual(
                ((self.root / name).lstat().st_ino, os.readlink(self.root / name)),
                identity,
            )

    def test_failed_atomic_use_keeps_previous_active_set_and_aliases(self):
        self.initialize()
        self.run_cli_in_process("create", "experiment")
        root = str(self.root)
        fault = self.fault_environment(
            f"""
            import os
            target = {str(self.root / "active")!r}
            original_replace = os.replace
            original_rename = os.rename
            def fail_at_active(source, destination, *args, **kwargs):
                if os.path.abspath(os.fspath(destination)) == target:
                    raise OSError("injected active replacement failure")
                return original_replace(source, destination, *args, **kwargs)
            def fail_rename_at_active(source, destination, *args, **kwargs):
                if os.path.abspath(os.fspath(destination)) == target:
                    raise OSError("injected active replacement failure")
                return original_rename(source, destination, *args, **kwargs)
            os.replace = fail_at_active
            os.rename = fail_rename_at_active
            """
        )
        aliases_before = {
            name: os.readlink(self.root / name)
            for name in ("active", "skills", ".skill-lock.json")
        }

        result = self.run_cli("use", "experiment", extra_environment=fault)

        self.assert_refused(result)
        self.assertEqual(
            {name: os.readlink(self.root / name) for name in aliases_before},
            aliases_before,
        )
        root_symlinks = {path.name for path in self.root.iterdir() if path.is_symlink()}
        self.assertEqual(root_symlinks, {"active", "skills", ".skill-lock.json"})
        self.assertTrue((Path(root) / "skillsets" / "experiment").is_dir())

    def test_interrupted_create_staging_is_refused_on_retry(self):
        self.initialize()
        marker = self.sandbox / "staging-path"
        destination = str(self.root / "skillsets" / "clone")
        fault = self._pause_create_after_staging(marker, destination)
        process = self.popen_cli(
            "create", "clone", "--from", "default", extra_environment=fault
        )
        try:
            deadline = time.monotonic() + 5
            while (
                not marker.exists()
                and process.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
            if not marker.exists():
                if process.poll() is None:
                    self.fail("create did not reach atomic staging placement")
                self.fail(
                    f"create exited before staging placement: {process.communicate()}"
                )
            staging = Path(marker.read_text(encoding="utf-8"))
            if not staging.is_absolute():
                staging = self.home / staging
            process.kill()
            process.communicate(timeout=2)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=2)

        self.assertTrue(os.path.lexists(staging))
        result = self.run_cli("create", "clone", "--from", "default")
        self.assert_refused(result)
        self.assertTrue(os.path.lexists(staging))
        self.assertFalse((self.root / "skillsets" / "clone").exists())
        self.assertIn(str(staging), result.stdout + result.stderr)

    def _pause_create_after_staging(self, marker, destination):
        return self.fault_environment(
            f"""
            import os
            import time
            from pathlib import Path
            destination = {destination!r}
            marker = Path({str(marker)!r})
            original_replace = os.replace
            original_rename = os.rename
            def stall_replace(source, target, *args, **kwargs):
                if os.path.abspath(os.fspath(target)) == destination:
                    marker.write_text(os.fspath(source), encoding="utf-8")
                    time.sleep(60)
                return original_replace(source, target, *args, **kwargs)
            def stall_rename(source, target, *args, **kwargs):
                if os.path.abspath(os.fspath(target)) == destination:
                    marker.write_text(os.fspath(source), encoding="utf-8")
                    time.sleep(60)
                return original_rename(source, target, *args, **kwargs)
            os.replace = stall_replace
            os.rename = stall_rename
            """
        )
