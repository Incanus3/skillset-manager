import os
import select
import shutil
import subprocess
import sys
import time

from tests.support import REPOSITORY_ROOT, SkillsetTestCase


class ZshCompletionTests(SkillsetTestCase):
    def test_zsh_completion_uses_stateful_nested_parser_contract(self):
        generated = self.run_cli("completions", "zsh")

        self.assertEqual(generated.returncode, 0, generated.stderr)
        self.assertEqual(generated.stderr, "")
        script = generated.stdout
        self.assertIn('case "${words[1]}" in', script)
        self.assertNotIn('case "${words[2]}" in', script)
        self.assertIn("{-f,--from=}'[clone from an existing skillset]", script)
        self.assertNotIn("{-f,--from}'[clone from an existing skillset]", script)
        outer_parser, nested_parsers = script.split('case "${words[1]}" in', 1)
        self.assertIn("_arguments -S -C \\", outer_parser)
        self.assertEqual(outer_parser.count("_arguments"), 1)
        self.assertIn("'augment:", outer_parser)
        self.assertEqual(nested_parsers.count("_arguments"), 14)
        self.assertEqual(nested_parsers.count("_arguments -S"), 14)
        self.assertEqual(script.count("_arguments"), 15)
        self.assertEqual(script.count("_arguments -S"), 15)
        self.assertEqual(script.count("_arguments -S -C"), 1)
        self.assertIn('-A "-*"', outer_parser)
        self.assertEqual(nested_parsers.count("&& return 0"), 17)
        self.assertIn(
            "_describe -t options 'option' list_options && return 0",
            nested_parsers,
        )
        self.assertIn("skills) return 0 ;;", script)
        self.assertIn(
            'if [[ "${zsh_eval_context[-1]}" == loadautofunc ]]; then',
            script,
        )
        self.assertIn('_skillset "$@"', script)
        self.assertIn("else\n    compdef _skillset skillset\nfi", script)

    def test_generated_zsh_completion_script_passes_syntax_check(self):
        zsh = shutil.which("zsh")
        if zsh is None:
            self.skipTest("zsh is not installed")

        generated = self.run_cli("completions", "zsh")

        self.assertEqual(generated.returncode, 0, generated.stderr)
        self.assertEqual(generated.stderr, "")
        self.assertIn("'augment:", generated.stdout)
        self.assertIn("augment)", generated.stdout)
        augment_branch = generated.stdout.split("augment)", 1)[1].split(";;", 1)[0]
        for candidate in (
            "'enable:",
            "'disable:",
            "'list:",
            "'skills:",
            "'--help:show help'",
            "'--verbose:show skill inventory'",
            "'--global:list global Auggie skills'",
            "'--local:list local Auggie skills'",
        ):
            with self.subTest(candidate=candidate):
                self.assertIn(candidate, augment_branch)
        parsed = subprocess.run(
            [zsh, "-n"],
            input=generated.stdout,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(parsed.returncode, 0, parsed.stderr)

    def test_generated_zsh_completion_runs_on_first_autoload_call(self):
        zsh = shutil.which("zsh")
        if zsh is None:
            self.skipTest("zsh is not installed")
        generated = self.run_cli("completions", "zsh")
        completion_directory = self.sandbox / "zsh-completions"
        completion_directory.mkdir()
        (completion_directory / "_skillset").write_text(
            generated.stdout, encoding="utf-8"
        )
        probe = r"""fpath=("$1" $fpath)
autoload -Uz compinit
compinit -D
_arguments() { print -r -- first-autoload-call; return 0; }
_skillset"""

        result = subprocess.run(
            [zsh, "-f", "-c", probe, "zsh", str(completion_directory)],
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "first-autoload-call\n")

    def test_generated_zsh_completion_behavior(self):
        zsh = shutil.which("zsh")
        if zsh is None:
            self.skipTest("zsh is not installed")
        self.initialize()
        self.make_set(self.root, "demo")
        generated = self.run_cli("completions", "zsh")
        self.assertEqual(generated.returncode, 0, generated.stderr)
        completion_directory = self.sandbox / "zsh-completions"
        completion_directory.mkdir()
        (completion_directory / "_skillset").write_text(
            generated.stdout, encoding="utf-8"
        )

        stub_directory = self.sandbox / "completion-list-bin"
        stub_directory.mkdir()
        stub = stub_directory / "skillset"
        stub.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = list ]; then\n'
            "    printf '%s\\n' '* default' 'demo'\n"
            "fi\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        stub_environment = self.environment(
            extra={
                "PATH": f"{stub_directory}:{os.environ.get('PATH', '')}",
            }
        )
        real_environment = self.environment(
            extra={
                "PATH": f"{REPOSITORY_ROOT / 'bin'}:{os.environ.get('PATH', '')}",
            }
        )

        cases = self._zsh_completion_cases()

        real_cases = (("skillset augment enable --local d", "default", "default"),)
        static_cases = tuple(case for case in cases if case not in real_cases)
        static_outputs = self._zsh_batch_completion_outputs(
            zsh, completion_directory, static_cases, stub_environment
        )
        real_outputs = self._zsh_batch_completion_outputs(
            zsh, completion_directory, real_cases, real_environment
        )

        self._assert_zsh_completion_outputs(cases, static_outputs, real_outputs)

    def _assert_zsh_completion_outputs(self, cases, static_outputs, real_outputs):
        for commandline, _expected_output, candidate in cases:
            with self.subTest(commandline=commandline):
                outputs = (
                    real_outputs
                    if commandline == "skillset augment enable --local d"
                    else static_outputs
                )
                output = outputs[commandline]
                if candidate is None:
                    self.assertNotIn("--verbose", output)
                    if commandline.startswith("skillset codex "):
                        for option in ("--project", "--global", "--local"):
                            if option not in commandline:
                                self.assertNotIn(option, output)
                else:
                    self.assertIn(candidate, output)
                if commandline in {
                    "skillset augment enable -- d",
                    "skillset augment disable -- d",
                }:
                    self.assertNotIn("--help", output)
                    self.assertNotIn("--global", output)
                    self.assertNotIn("--local", output)
                if commandline == "skillset augment skills list --global --l":
                    self.assertNotIn("--local", output)

    def _zsh_batch_completion_outputs(
        self, zsh, completion_directory, cases, environment
    ):
        master, slave = os.openpty()

        # Give Zsh a controlling terminal from inside the new session.
        launch_zsh = (
            "import fcntl, os, sys, termios\n"
            "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
            "os.execv(sys.argv[1], sys.argv[1:])\n"
        )
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", launch_zsh, zsh, "-f", "-i"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=environment,
            start_new_session=True,
        )
        os.close(slave)

        outputs = {}
        try:
            setup = (
                "PS1=$'\\x1e'\n"
                f"fpath=({completion_directory} $fpath)\n"
                "autoload -Uz compinit\n"
                "compinit -D\n"
            )
            os.write(master, setup.encode("utf-8"))
            self._read_zsh_pty_until(master, b"\x1e")
            for commandline, expected_output, _candidate in cases:
                os.write(master, commandline.encode("utf-8") + b"\t\t")
                outputs[commandline] = self._read_zsh_pty_until(
                    master, expected_output.encode("utf-8")
                )
                os.write(master, b"\x03")
                reset_output = self._read_zsh_pty_until(master, b"\x07", b"\x1e")
                if "\x1e" not in reset_output:
                    os.write(master, b"\n")
                    self._read_zsh_pty_until(master, b"\x1e")
            os.write(master, b"exit 0\n")
        finally:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            os.close(master)

        self.assertEqual(process.returncode, 0)
        return outputs

    def _read_zsh_pty_until(self, master, *markers):
        output = b""
        deadline = time.monotonic() + 5
        while not any(marker in output for marker in markers):
            ready, _write, _errors = select.select(
                [master], [], [], max(0.0, deadline - time.monotonic())
            )
            self.assertTrue(ready, output.decode("utf-8", "replace"))
            output += os.read(master, 4096)
        return output.decode("utf-8", "replace")

    def _zsh_completion_cases(self):
        cases = self._zsh_augment_completion_cases()
        project_cases = []
        for command in ("enable", "disable", "list"):
            project_cases.append(
                (f"skillset codex {command} --p", "--project", "--project")
            )
            if command != "list":
                project_cases.extend(
                    (
                        (
                            f"skillset codex {command} default --p",
                            "--project",
                            "--project",
                        ),
                        (f"skillset codex {command} --project d", "default", "default"),
                        (f"skillset codex {command} -- --p", "\x07", None),
                        (
                            f"skillset codex {command} --project -- d",
                            "default",
                            "default",
                        ),
                    )
                )
            for scope in ("--project", "--global", "--local", "-g", "-l"):
                for alternative in ("--p", "--g", "--l"):
                    project_cases.append(
                        (
                            f"skillset codex {command} {scope} {alternative}",
                            "\x07",
                            None,
                        )
                    )
                if command != "list":
                    project_cases.append(
                        (f"skillset codex {command} default {scope} --p", "\x07", None)
                    )
        for command in ("enable", "disable", "list"):
            project_cases.extend(
                (
                    (f"skillset claude {command} --p", "--project", "--project"),
                    (f"skillset claude {command} --local --p", "\x07", None),
                    (f"skillset augment {command} --p", "\x07", None),
                )
            )
        project_cases.append(
            ("skillset claude enable --project d", "default", "default")
        )
        project_cases.append(("skillset _project", "\x07", None))
        cases += tuple(project_cases)
        return cases

    def _zsh_augment_completion_cases(self):
        return (
            ("skillset augment e", "enable", "enable"),
            ("skillset augment --h", "--help", "--help"),
            ("skillset augment enable --local d", "default", "default"),
            ("skillset augment disable --global d", "default", "default"),
            ("skillset augment enable -- d", "default", "default"),
            ("skillset augment disable -- d", "default", "default"),
            ("skillset augment enable --l", "--local", "--local"),
            ("skillset augment list --v", "--verbose", "--verbose"),
            ("skillset augment list --g", "--global", "--global"),
            ("skillset augment list --l", "--local", "--local"),
            ("skillset augment skills l", "list", "list"),
            ("skillset augment skills --h", "--help", "--help"),
            (
                "skillset augment skills list --v",
                "--verbose",
                "--verbose",
            ),
            (
                "skillset augment skills list --g",
                "--global",
                "--global",
            ),
            (
                "skillset augment skills list --l",
                "--local",
                "--local",
            ),
            (
                "skillset augment skills list --global --l",
                "\x07",
                None,
            ),
            ("skillset augment skills list -- --v", "\x07", None),
        )
