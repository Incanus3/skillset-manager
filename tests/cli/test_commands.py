import contextlib
import io
import os
import re
import sys

from tests.support import SkillsetTestCase

from skillset.cli import parser


class CliTests(SkillsetTestCase):
    def assert_parser_rejects(self, arguments):
        with (
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as raised,
        ):
            parser().parse_args(list(arguments))
        self.assertEqual(raised.exception.code, 2)

    def test_help_includes_exact_supported_commands(self):
        result = self.run_cli("--help")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("create a skillset", result.stdout)
        self.assertNotIn("create an inactive skillset", result.stdout)
        command_group = re.search(r"\{([^}]+)\}", result.stdout)
        self.assertIsNotNone(command_group, result.stdout)
        self.assertEqual(
            set(command_group.group(1).split(",")),
            {
                "init",
                "create",
                "use",
                "rename",
                "remove",
                "codex",
                "claude",
                "augment",
                "skills",
                "list",
                "current",
                "show",
                "doctor",
                "completions",
            },
        )

    def test_in_process_cli_helper_restores_process_globals_after_parser_exit(self):
        original_environment = os.environ.copy()
        original_directory = os.getcwd()
        original_argv = sys.argv
        original_stdin = sys.stdin
        original_stdout = sys.stdout
        original_stderr = sys.stderr

        result = self.run_cli_in_process(
            "unknown-command",
            cwd=self.sandbox,
            extra_environment={"SKILLSET_IN_PROCESS_TEST": "command"},
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("usage: skillset", result.stderr)
        self.assertEqual(os.environ, original_environment)
        self.assertEqual(os.getcwd(), original_directory)
        self.assertIs(sys.argv, original_argv)
        self.assertIs(sys.stdin, original_stdin)
        self.assertIs(sys.stdout, original_stdout)
        self.assertIs(sys.stderr, original_stderr)

    def test_cli_module_imports_no_command_or_lock_modules(self):
        result = self.run_import_probe("--help")

        self.assertEqual(result["returncode"], 0)
        self.assertFalse(
            {
                "skillset.augment",
                "skillset.augment_discovery",
                "skillset.claude",
                "skillset.codex",
                "skillset.completions",
                "skillset.delegate",
                "skillset.doctor",
                "skillset.layout",
                "skillset.metadata",
                "skillset.operations",
            }
            & set(result["initial_modules"])
        )

    def test_help_and_parse_rejection_import_no_command_modules(self):
        for arguments, expected_returncode in (
            (("--help",), 0),
            (("unknown",), 2),
        ):
            with self.subTest(arguments=arguments):
                result = self.run_import_probe(*arguments)
                self.assertEqual(result["returncode"], expected_returncode)
                self.assertEqual(result["loaded_modules"], [])

    def test_completions_imports_only_completion_emitter(self):
        result = self.run_import_probe("completions", "bash")

        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["stderr"], "")
        self.assertIn("complete", result["stdout"])
        self.assertEqual(result["loaded_modules"], ["skillset.completions"])

    def test_list_imports_only_list_implementation_and_lock_helpers(self):
        self.initialize()

        result = self.run_import_probe("list")

        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["stderr"], "")
        self.assertEqual(
            result["loaded_modules"],
            ["skillset.layout", "skillset.metadata"],
        )

    def test_scoped_command_help_describes_each_default(self):
        for integration, directory in (
            ("codex", ".codex"),
            ("claude", ".claude"),
            ("augment", ".augment"),
        ):
            for command in ("enable", "disable"):
                with self.subTest(integration=integration, command=command):
                    result = self.run_cli_in_process(integration, command, "--help")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(
                        f"~/{directory} directory (default)",
                        result.stdout,
                    )
            with self.subTest(integration=integration, command="list"):
                result = self.run_cli_in_process(integration, "list", "--help")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"~/{directory} directory", result.stdout)
                self.assertNotIn(
                    f"~/{directory} directory (default)",
                    result.stdout,
                )

    def test_augment_skills_list_help_describes_available_flags(self):
        result = self.run_cli("augment", "skills", "list", "--help")

        self.assertEqual(result.returncode, 0, result.stderr)
        expected_help = {
            "--global": "filter effective winners from all User roots",
            "--local": "filter effective winners from all Workspace roots",
        }
        for option, description in expected_help.items():
            with self.subTest(option=option):
                self.assertIn(option, result.stdout)
                self.assertIn(description, result.stdout)
        self.assertIn("--verbose", result.stdout)
        self.assertNotIn("manage the global ~/.augment directory", result.stdout)

    def test_noninitializing_commands_share_invalid_layout_fail_fast_boundary(self):
        self.initialize()
        self.make_set(self.root, "victim")
        staging = self.root / ".skillset-use.staging"
        staging.write_text("common invalid state\n", encoding="utf-8")
        environment, record = self.fake_npx_environment()
        before = self.filesystem_snapshot(self.home)
        commands = (
            ("create", "new"),
            ("use", "default"),
            ("rename", "victim", "renamed"),
            ("remove", "victim", "--yes"),
            ("list",),
            ("codex", "list"),
            ("current",),
            ("show", "default"),
            ("skills", "list"),
        )

        for arguments in commands:
            with self.subTest(command=arguments[0]):
                result = self.run_cli(
                    *arguments, extra_environment=environment, input_text="yes\n"
                )
                self.assert_refused(result)
                self.assertIn(str(staging), result.stdout + result.stderr)
                self.assertNotIn("Remove skillset", result.stderr)
                self.assertEqual(self.filesystem_snapshot(self.home), before)
                self.assertFalse(record.exists(), f"{arguments[0]} invoked npx")

    def test_complete_command_workflow_and_managed_delegation(self):
        environment, record = self.fake_npx_environment()

        initialized = self.run_cli("init", "baseline")
        created = self.run_cli("create", "experiment")
        activated = self.run_cli("use", "experiment")
        listed = self.run_cli("list")
        current = self.run_cli("current")
        shown = self.run_cli("show", "experiment")
        renamed = self.run_cli("rename", "experiment", "trial")
        removed = self.run_cli("remove", "baseline", "--yes")
        delegated = self.run_cli(
            "skills", "list", "--json", extra_environment=environment
        )
        diagnosed = self.run_cli("doctor")

        for result in (
            initialized,
            created,
            activated,
            listed,
            current,
            shown,
            renamed,
            removed,
            delegated,
            diagnosed,
        ):
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(listed.stdout, "baseline\n* experiment\n")
        self.assertEqual(current.stdout, "experiment\n")
        self.assertEqual(shown.stdout, "No skills installed.\n")
        self.assert_aliases(self.root, "trial")
        self.assertFalse(os.path.lexists(self.root / "skillsets" / "baseline"))
        self.assert_fake_argv(record, ["skills", "list", "--json", "--global"])
        self.assert_no_doctor_findings(diagnosed)

    def test_list_sorts_set_names_and_marks_only_the_active_set(self):
        self.initialize("middle")
        self.make_set(self.root, "zeta")
        self.make_set(self.root, "alpha")

        result = self.run_cli_in_process("list")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "alpha\n* middle\nzeta\n")
        self.assertEqual(result.stderr, "")

    def test_argparse_usage_errors_exit_two(self):
        cases = self._argparse_usage_cases()
        for arguments in cases:
            with self.subTest(arguments=arguments):
                self.assert_parser_rejects(arguments)

        for arguments in (
            (),
            ("init", "default", "extra"),
            ("create", "new", "--unknown"),
            ("codex", "enable", "default", "--global", "--local"),
        ):
            with self.subTest(executable_arguments=arguments):
                result = self.run_cli(*arguments)
                self.assertEqual(result.returncode, 2, (result.stdout, result.stderr))
                self.assertIn("usage: skillset", result.stderr)
                self.assertIn("error:", result.stderr)

    def _argparse_usage_cases(self):
        cases = [
            (),
            ("init",),
            ("init", "default", "extra"),
            ("create",),
            ("create", "copy", "--from"),
            ("create", "new", "--unknown"),
            ("use",),
            ("rename",),
            ("rename", "old"),
            ("rename", "old", "new", "extra"),
            ("remove",),
            ("remove", "default", "extra"),
            ("remove", "default", "--unknown"),
            ("list", "extra"),
            ("list", "--unknown"),
            *self._integration_usage_cases(),
            ("current", "extra"),
            ("current", "--verbose"),
            ("show", "default", "extra"),
            ("doctor", "extra"),
            ("completions",),
            ("completions", "powershell"),
            ("completions", "--powershell"),
            ("completions", "bash", "extra"),
            ("unknown-command",),
        ]
        return cases

    def _integration_usage_cases(self):
        return [
            ("codex",),
            ("codex", "unknown"),
            ("codex", "enable"),
            ("codex", "disable"),
            ("codex", "list", "extra"),
            ("codex", "list", "--unknown"),
            ("codex", "enable", "default", "--global", "--local"),
            ("codex", "list", "--global", "--local"),
            ("claude",),
            ("claude", "unknown"),
            ("claude", "enable"),
            ("claude", "disable"),
            ("claude", "list", "extra"),
            ("claude", "list", "--unknown"),
            ("claude", "enable", "default", "--global", "--local"),
            ("claude", "list", "--global", "--local"),
            ("augment",),
            ("augment", "unknown"),
            ("augment", "enable"),
            ("augment", "disable"),
            ("augment", "list", "extra"),
            ("augment", "list", "--unknown"),
            ("augment", "enable", "default", "--global", "--local"),
            ("augment", "list", "--global", "--local"),
            ("augment", "skills"),
            ("augment", "skills", "unknown"),
            ("augment", "skills", "list", "extra"),
            ("augment", "skills", "list", "--unknown"),
            ("augment", "skills", "list", "--global", "--local"),
        ]

    def test_invalid_names_are_operational_errors_and_cannot_escape_skillsets(self):
        invalid_names = [
            "../escape",
            "a/b",
            ".hidden",
            "Upper",
            "two words",
            "-lead",
            "_lead",
        ]
        for name in invalid_names:
            with self.subTest(validator_name=name):
                self.assert_invalid_name(name)

        init_home = self.new_home("invalid-init")
        init_result = self.run_cli_in_process("init", "../escape", home=init_home)
        self.assert_refused(init_result)
        self.assertFalse((init_home / ".agents" / "skillsets").exists())
        self.assertFalse((init_home / ".agents" / "escape").exists())

        self.initialize()
        for arguments, missing_path in (
            (("create", "Upper"), self.root / "skillsets" / "Upper"),
            (("use", "a/b"), None),
            (("rename", "default", ".hidden"), self.root / "skillsets" / ".hidden"),
            (
                ("create", "copy", "--from", "../default"),
                self.root / "skillsets" / "copy",
            ),
        ):
            with self.subTest(command=arguments[0], arguments=arguments):
                before = self.filesystem_snapshot(self.home)
                result = (
                    self.run_cli_in_process(*arguments)
                    if arguments
                    in (
                        ("create", "Upper"),
                        ("use", "a/b"),
                        ("rename", "default", ".hidden"),
                    )
                    else self.run_cli(*arguments)
                )
                self.assert_refused(result)
                self.assertEqual(self.filesystem_snapshot(self.home), before)
                if missing_path is not None:
                    self.assertFalse(os.path.lexists(missing_path))

    def test_hidden_skillset_metadata_is_ignored(self):
        self.initialize()
        self.make_set(self.root, "extra")
        (self.root / "skillsets" / ".git").mkdir()

        for arguments in (("doctor",), ("list",), ("list", "--verbose")):
            with self.subTest(arguments=arguments):
                result = (
                    self.run_cli_in_process(*arguments)
                    if arguments in (("list",), ("list", "--verbose"))
                    else self.run_cli(*arguments)
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(".git", result.stdout)
