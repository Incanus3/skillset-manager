import fcntl
import os
import shutil
import signal

from tests.support import SkillsetTestCase


class DelegationTests(SkillsetTestCase):
    def test_skills_appends_global_to_scoped_upstream_commands(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        cases = (
            (
                ("add", "owner/repository", "--skill", "alpha"),
                ["skills", "add", "owner/repository", "--skill", "alpha", "--global"],
            ),
            (("list", "--json"), ["skills", "list", "--json", "--global"]),
            (("ls",), ["skills", "ls", "--global"]),
            (
                ("remove", "alpha", "beta"),
                ["skills", "remove", "alpha", "beta", "--global"],
            ),
            (("rm", "alpha"), ["skills", "rm", "alpha", "--global"]),
            (("update", "alpha"), ["skills", "update", "alpha", "--global"]),
        )
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                record.unlink(missing_ok=True)
                result = self.run_cli(
                    "skills", *arguments, extra_environment=environment
                )
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assert_fake_argv(record, expected)

    def test_skills_preserves_existing_global_flags_without_adding_duplicates(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        cases = (
            (
                ("add", "source", "-g", "--agent", "cursor"),
                ["skills", "add", "source", "-g", "--agent", "cursor"],
            ),
            (
                ("remove", "alpha", "--global"),
                ["skills", "remove", "alpha", "--global"],
            ),
        )
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                record.unlink(missing_ok=True)
                result = self.run_cli(
                    "skills", *arguments, extra_environment=environment
                )
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                payload = self.assert_fake_argv(record, expected)
                self.assertEqual(
                    sum(flag in ("-g", "--global") for flag in payload["argv"]), 1
                )

    def test_skills_rejects_project_scope_for_scoped_commands_without_child(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        for command in ("add", "list", "ls", "remove", "rm", "update"):
            for project_flag in ("-p", "--project"):
                with self.subTest(command=command, project_flag=project_flag):
                    record.unlink(missing_ok=True)
                    result = self.run_cli(
                        "skills",
                        command,
                        "alpha",
                        project_flag,
                        extra_environment=environment,
                    )
                    self.assertEqual(
                        result.returncode, 2, (result.stdout, result.stderr)
                    )
                    self.assertIn("project", (result.stdout + result.stderr).lower())
                    self.assertFalse(record.exists(), "project scope invoked npx")

    def test_skills_passes_scope_free_and_empty_arguments_unchanged(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        cases = (
            ((), ["skills"]),
            (("-h",), ["skills", "-h"]),
            (("--help",), ["skills", "--help"]),
            (
                ("find", "formatters", "--limit", "2"),
                ["skills", "find", "formatters", "--limit", "2"],
            ),
            (
                ("use", "alpha", "--agent", "cursor"),
                ["skills", "use", "alpha", "--agent", "cursor"],
            ),
            (("init", "--yes"), ["skills", "init", "--yes"]),
        )
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                record.unlink(missing_ok=True)
                result = self.run_cli(
                    "skills", *arguments, extra_environment=environment
                )
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assert_fake_argv(record, expected)

    def test_skills_passes_unknown_command_unchanged_with_scope_warning(self):
        self.initialize()
        environment, record = self.fake_npx_environment()

        result = self.run_cli(
            "skills",
            "future-command",
            "two words",
            "--option=value",
            extra_environment=environment,
        )

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assert_fake_argv(
            record, ["skills", "future-command", "two words", "--option=value"]
        )
        warning = result.stderr.lower()
        self.assertIn("warning", warning)
        self.assertIn("global", warning)
        self.assertIn("inject", warning)
        self.assertRegex(warning, r"\b(no|not|without)\b")

    def test_skills_preserves_arbitrary_argument_boundaries_and_order(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        arguments = ("add", "source with spaces", "", "--tag=a b", "--", "-literal")

        result = self.run_cli("skills", *arguments, extra_environment=environment)

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assert_fake_argv(
            record,
            [
                "skills",
                "add",
                "source with spaces",
                "",
                "--tag=a b",
                "--global",
                "--",
                "-literal",
            ],
        )

    def test_skills_treats_scope_flags_after_option_terminator_as_literals(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        cases = (
            (
                ("add", "source", "--", "--global"),
                ["skills", "add", "source", "--global", "--", "--global"],
            ),
            (
                ("remove", "alpha", "--", "--project"),
                ["skills", "remove", "alpha", "--global", "--", "--project"],
            ),
        )
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                record.unlink(missing_ok=True)
                result = self.run_cli(
                    "skills", *arguments, extra_environment=environment
                )
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assert_fake_argv(record, expected)

    def test_skills_removes_xdg_state_home_only_from_child_environment(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        sentinel = str(self.sandbox / "caller-xdg-state")
        environment["XDG_STATE_HOME"] = sentinel
        existed = "XDG_STATE_HOME" in os.environ
        original = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = sentinel
        try:
            result = self.run_cli("skills", "list", extra_environment=environment)
            self.assertEqual(os.environ.get("XDG_STATE_HOME"), sentinel)
        finally:
            if existed:
                os.environ["XDG_STATE_HOME"] = original
            else:
                os.environ.pop("XDG_STATE_HOME", None)

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        payload = self.assert_fake_argv(record, ["skills", "list", "--global"])
        self.assertFalse(payload["environment"]["XDG_STATE_HOME_present"])
        self.assertIsNone(payload["environment"]["XDG_STATE_HOME"])

    def test_skills_child_behaviorally_inherits_stdin_stdout_and_stderr(self):
        self.initialize()
        environment, _record = self.fake_npx_environment()
        environment["FAKE_NPX_ECHO_STDIN"] = "1"
        payload = "first line\nsecond line with spaces\n"

        result = self.run_cli(
            "skills",
            "find",
            "alpha",
            extra_environment=environment,
            input_text=payload,
        )

        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(result.stdout, payload)
        self.assertEqual(result.stderr, payload)

    def test_skills_returns_exact_nonzero_upstream_status(self):
        self.initialize()
        environment, _record = self.fake_npx_environment()
        environment["FAKE_NPX_STATUS"] = "37"

        result = self.run_cli("skills", "find", "alpha", extra_environment=environment)

        self.assertEqual(result.returncode, 37, (result.stdout, result.stderr))

    def test_skills_signal_reaches_child_without_leaving_it_orphaned(self):
        self.initialize()
        environment, record = self.fake_npx_environment()
        ready = self.sandbox / "signal-child-ready"
        release = self.sandbox / "signal-child-release"
        received = self.sandbox / "signal-child-received"
        environment.update(
            {
                "FAKE_NPX_READY": str(ready),
                "FAKE_NPX_WAIT_FOR": str(release),
                "FAKE_NPX_SIGNAL": str(received),
                "FAKE_NPX_SIGNAL_STATUS": "73",
            }
        )
        process = self.popen_cli(
            "skills",
            "find",
            "alpha",
            extra_environment=environment,
            start_new_session=True,
        )
        try:
            self.wait_for_path(ready, process)
            child_pid = self.assert_fake_argv(record, ["skills", "find", "alpha"])[
                "pid"
            ]
            os.killpg(os.getpgid(process.pid), signal.SIGINT)
            stdout, stderr = process.communicate(timeout=5)
            self.wait_for_path(received)
            self.assertEqual(int(received.read_text(encoding="utf-8")), signal.SIGINT)
            self.wait_for_pid_exit(child_pid)
        finally:
            if process.poll() is None:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                process.communicate(timeout=2)
        self.assertEqual(process.returncode, 73, (stdout, stderr))

    def test_skills_holds_advisory_lock_for_child_lifetime_and_blocks_management(self):
        self.initialize()
        environment, _record = self.fake_npx_environment()
        child_ready = self.sandbox / "locking-child-ready"
        child_release = self.sandbox / "locking-child-release"
        lock_attempted = self.sandbox / "management-lock-attempted"
        environment.update(
            {
                "FAKE_NPX_READY": str(child_ready),
                "FAKE_NPX_WAIT_FOR": str(child_release),
            }
        )
        delegated = self.popen_cli("skills", "list", extra_environment=environment)
        management = None
        try:
            self.wait_for_path(child_ready, delegated)
            with (
                (self.root / ".skillset.lock").open("a+") as probe,
                self.assertRaises(BlockingIOError),
            ):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

            fault = self.fault_environment(
                f"""
                import fcntl
                from pathlib import Path
                marker = Path({str(lock_attempted)!r})
                original_flock = fcntl.flock
                def marked_flock(file, operation):
                    if operation & fcntl.LOCK_EX:
                        marker.write_text("attempted", encoding="utf-8")
                    return original_flock(file, operation)
                fcntl.flock = marked_flock
                """
            )
            management = self.popen_cli("create", "blocked", extra_environment=fault)
            self.wait_for_path(lock_attempted, management)
            self.assertIsNone(
                management.poll(), "management did not block on delegation"
            )
            self.assertFalse((self.root / "skillsets" / "blocked").exists())

            child_release.write_text("release", encoding="utf-8")
            delegated_output = delegated.communicate(timeout=5)
            management_output = management.communicate(timeout=5)
            self.assertEqual(delegated.returncode, 0, delegated_output)
            self.assertEqual(management.returncode, 0, management_output)
            self.assertTrue((self.root / "skillsets" / "blocked").is_dir())
        finally:
            child_release.touch()
            for process in (delegated, management):
                if process is not None and process.poll() is None:
                    process.kill()
                    process.communicate(timeout=2)

    def test_skills_refuses_uninitialized_and_invalid_layouts_without_child(self):
        uninitialized = self.new_home("delegation-uninitialized")
        environment, record = self.fake_npx_environment(uninitialized)
        result = self.run_cli(
            "skills", "list", home=uninitialized, extra_environment=environment
        )
        self.assert_refused(result)
        self.assertFalse(record.exists(), "uninitialized delegation invoked npx")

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
        for index, (label, mutate) in enumerate(mutations.items()):
            with self.subTest(layout=label):
                home = self.new_home(f"delegation-invalid-{index}")
                root = self.make_managed_layout(home)
                mutate(root)
                environment, record = self.fake_npx_environment(home)
                result = self.run_cli(
                    "skills", "list", home=home, extra_environment=environment
                )
                self.assert_refused(result)
                self.assertFalse(record.exists(), f"{label} invoked npx")
