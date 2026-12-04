import os
import shutil
import subprocess

from tests.support import REPOSITORY_ROOT, SkillsetTestCase


class CompletionsTests(SkillsetTestCase):
    def test_augment_skills_list_completion_descriptions_use_discovery_roots(self):
        for shell in ("zsh", "fish"):
            with self.subTest(shell=shell):
                result = self.run_cli("completions", shell)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(
                    "Filter effective winners from all User roots", result.stdout
                )
                self.assertIn(
                    "Filter effective winners from all Workspace roots", result.stdout
                )

    def test_completions_emit_deterministic_scripts_without_managed_state(self):
        before = self.filesystem_snapshot(self.home)
        for shell in ("bash", "zsh", "fish"):
            with self.subTest(shell=shell):
                first = self.run_cli_in_process("completions", shell)
                second = self.run_cli_in_process("completions", shell)
                self.assertEqual(first.returncode, 0, first.stderr)
                self.assertEqual(first.stderr, "")
                self.assertEqual(first.stdout, second.stdout)
                self.assertTrue(first.stdout.strip())
                self.assertTrue(first.stdout.endswith("\n"))
                self.assertFalse(first.stdout.endswith("\n\n"))
                self.assertIn("skillset", first.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_completions_bypass_malformed_managed_state_without_mutation(self):
        self.root.mkdir()
        (self.root / "active").write_text("not a managed symlink", encoding="utf-8")
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli("completions", "bash")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertIn("complete", result.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_completion_scripts_include_the_complete_wrapper_grammar(self):
        commands = (
            "init",
            "create",
            "use",
            "rename",
            "remove",
            "list",
            "codex",
            "claude",
            "augment",
            "current",
            "show",
            "doctor",
            "skills",
            "completions",
        )
        for shell in ("bash", "zsh", "fish"):
            with self.subTest(shell=shell):
                script = self.run_cli("completions", shell).stdout
                for command in commands:
                    self.assertIn(command, script)
                options = (
                    ("-l help", "-l from", "-l use", "-l yes", "-l verbose", "-l fix")
                    if shell == "fish"
                    else ("--help", "--from", "--use", "--yes", "--verbose", "--fix")
                )
                for option in options:
                    self.assertIn(option, script)
                self.assertIn("skillset list", script)
                self.assertIn("2>/dev/null", script)

    def test_bash_completion_is_contextual_and_uses_managed_names(self):
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        self.initialize()
        self.make_set(self.root, "demo")
        generated = self.run_cli("completions", "bash")
        script = self.sandbox / "skillset.bash"
        script.write_text(generated.stdout, encoding="utf-8")
        environment = self.environment(
            extra={"PATH": f"{REPOSITORY_ROOT / 'bin'}:{os.environ.get('PATH', '')}"}
        )
        probe = (
            self._bash_top_level_completion_probe()
            + self._bash_harness_completion_probe()
        )
        result = subprocess.run(
            [bash, "-c", probe, "bash", str(script)],
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "top:show",
                "use:default demo",
                "from:--from=default --from=demo",
                "from-split:default demo",
                "from-empty:default demo",
                "from-separated:default demo",
                "new:0",
                "terminator:0",
                "skills:0",
                "codex-command:enable",
                "codex-enable:default demo",
                "codex-local-enable:default demo",
                "codex-flag-before:--local",
                "codex-flag-after:--local",
                "codex-list:--verbose",
                "claude-command:enable",
                "claude-local-enable:default demo",
                "claude-flag-before:--local",
                "claude-flag-after:--local",
                "claude-terminator:default demo",
                "claude-list:--verbose",
                "augment-command:enable",
                "augment-enable-local:default demo",
                "augment-disable-global:default demo",
                "augment-flag:--local",
                "augment-list-verbose:--verbose",
                "augment-list-global:--global",
                "augment-list-local:--local",
                "augment-skills:list",
                "augment-skills-list:--verbose",
                "augment-skills-list-global:--global",
                "augment-skills-list-local:--local",
            ],
        )

        self._assert_bash_project_completions(bash, script, environment)

    def _assert_bash_project_completions(self, bash, script, environment):
        project_cases = {}
        for command in ("enable", "disable", "list"):
            for words in (
                (("--p",), ("default", "--p")) if command != "list" else (("--p",),)
            ):
                project_cases[("codex", command, *words)] = ["--project"]
            for scope in ("--project", "--global", "--local", "-g", "-l"):
                for words in (
                    ((scope, "--"), ("default", scope, "--"))
                    if command != "list"
                    else ((scope, "--"),)
                ):
                    project_cases[("codex", command, *words)] = (
                        ["--help", "--verbose"] if command == "list" else ["--help"]
                    )
            if command != "list":
                project_cases[("codex", command, "--project", "d")] = [
                    "default",
                    "demo",
                ]
                project_cases[("codex", command, "--", "--p")] = []
                project_cases[("codex", command, "--project", "--", "d")] = [
                    "default",
                    "demo",
                ]
        for command in ("enable", "disable", "list"):
            project_cases[("claude", command, "--p")] = ["--project"]
            project_cases[("claude", command, "--local", "--p")] = []
            project_cases[("augment", command, "--p")] = []
        project_cases[("claude", "enable", "--project", "d")] = ["default", "demo"]
        project_cases[("_project",)] = []
        commands = ['source "$1"']
        for words in project_cases:
            commands.append(
                "COMP_WORDS=(skillset "
                + " ".join(words)
                + "); COMP_CWORD="
                + str(len(words))
                + "; _skillset_completion"
            )
            commands.append('printf "[%s]\\n" "${COMPREPLY[*]}"')
        checked = subprocess.run(
            [bash, "-c", "\n".join(commands), "bash", str(script)],
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(
            checked.stdout.splitlines(),
            ["[" + " ".join(expected) + "]" for expected in project_cases.values()],
        )

    def _bash_top_level_completion_probe(self):
        return r"""source "$1"
COMP_WORDS=(skillset sh); COMP_CWORD=1; _skillset_completion
printf 'top:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset use d); COMP_CWORD=2; _skillset_completion
printf 'use:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset create --from=d); COMP_CWORD=2; _skillset_completion
printf 'from:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset create --from = d); COMP_CWORD=4; _skillset_completion
printf 'from-split:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset create --from =); COMP_CWORD=3; _skillset_completion skillset '' --from
printf 'from-empty:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset create --from d); COMP_CWORD=3; _skillset_completion
printf 'from-separated:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset rename default n); COMP_CWORD=3; _skillset_completion
printf 'new:%s\n' "${#COMPREPLY[@]}"
COMP_WORDS=(skillset use -- -); COMP_CWORD=3; _skillset_completion
printf 'terminator:%s\n' "${#COMPREPLY[@]}"
COMP_WORDS=(skillset skills l); COMP_CWORD=2; _skillset_completion
printf 'skills:%s\n' "${#COMPREPLY[@]}"
"""

    def _bash_harness_completion_probe(self):
        return r'''COMP_WORDS=(skillset codex e); COMP_CWORD=2; _skillset_completion
printf 'codex-command:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset codex enable d); COMP_CWORD=3; _skillset_completion
printf 'codex-enable:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset codex enable --local d); COMP_CWORD=4; _skillset_completion
printf 'codex-local-enable:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset codex enable --l); COMP_CWORD=3; _skillset_completion
printf 'codex-flag-before:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset codex enable default --l); COMP_CWORD=4; _skillset_completion
printf 'codex-flag-after:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset codex list --v); COMP_CWORD=3; _skillset_completion
printf 'codex-list:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset claude e); COMP_CWORD=2; _skillset_completion
printf 'claude-command:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset claude enable --local d); COMP_CWORD=4; _skillset_completion
printf 'claude-local-enable:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset claude enable --l); COMP_CWORD=3; _skillset_completion
printf 'claude-flag-before:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset claude enable default --l); COMP_CWORD=4; _skillset_completion
printf 'claude-flag-after:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset claude enable -- ""); COMP_CWORD=4; _skillset_completion
printf 'claude-terminator:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset claude list --v); COMP_CWORD=3; _skillset_completion
printf 'claude-list:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment e); COMP_CWORD=2; _skillset_completion
printf 'augment-command:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment enable --local d); COMP_CWORD=4; _skillset_completion
printf 'augment-enable-local:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment disable --global d); COMP_CWORD=4; _skillset_completion
printf 'augment-disable-global:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment enable --l); COMP_CWORD=3; _skillset_completion
printf 'augment-flag:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment list --v); COMP_CWORD=3; _skillset_completion
printf 'augment-list-verbose:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment list --g); COMP_CWORD=3; _skillset_completion
printf 'augment-list-global:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment list --l); COMP_CWORD=3; _skillset_completion
printf 'augment-list-local:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment skills l); COMP_CWORD=3; _skillset_completion
printf 'augment-skills:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment skills list --v); COMP_CWORD=4; _skillset_completion
printf 'augment-skills-list:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment skills list --g); COMP_CWORD=4; _skillset_completion
printf 'augment-skills-list-global:%s\n' "${COMPREPLY[*]}"
COMP_WORDS=(skillset augment skills list --l); COMP_CWORD=4; _skillset_completion
printf 'augment-skills-list-local:%s\n' "${COMPREPLY[*]}"'''

    def test_completion_name_lookup_discards_stdout_on_failure(self):
        stub_directory = self.sandbox / "failed-list-bin"
        stub_directory.mkdir()
        stub = stub_directory / "skillset"
        stub.write_text("#!/bin/sh\nprintf '%s\\n' phantom\nexit 1\n", encoding="utf-8")
        stub.chmod(0o755)
        environment = self.environment(
            extra={"PATH": f"{stub_directory}:{os.environ.get('PATH', '')}"}
        )

        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        bash_script = self.sandbox / "failed-list.bash"
        bash_script.write_text(
            self.run_cli("completions", "bash").stdout, encoding="utf-8"
        )
        bash_probe = r'''source "$1"
COMP_WORDS=(skillset use p); COMP_CWORD=2; _skillset_completion
printf '%s\n' "${#COMPREPLY[@]}"'''
        bash_result = subprocess.run(
            [bash, "-c", bash_probe, "bash", str(bash_script)],
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(bash_result.returncode, 0, bash_result.stderr)
        self.assertEqual(bash_result.stdout, "0\n")

        zsh_script = self.run_cli("completions", "zsh").stdout
        self.assertIn(
            'output="$(command skillset list 2>/dev/null)" || return 0',
            zsh_script,
        )

        self._assert_fish_discards_failed_lookup_output(environment)

    def _assert_fish_discards_failed_lookup_output(self, environment):
        fish = shutil.which("fish")
        if fish is not None:
            fish_script = self.sandbox / "failed-list.fish"
            fish_script.write_text(
                self.run_cli("completions", "fish").stdout, encoding="utf-8"
            )
            fish_result = subprocess.run(
                [
                    fish,
                    "-c",
                    "source $argv[1]; complete -C 'skillset use p'",
                    str(fish_script),
                ],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(fish_result.returncode, 0, fish_result.stderr)
            self.assertEqual(fish_result.stdout, "")

    def test_generated_completion_scripts_pass_available_shell_syntax_checks(self):
        checked = []
        for shell in ("bash", "zsh", "fish"):
            executable = shutil.which(shell)
            if executable is None:
                continue
            with self.subTest(shell=shell):
                generated = self.run_cli("completions", shell)
                checked.append(shell)
                self.assertEqual(generated.returncode, 0, generated.stderr)
                parsed = subprocess.run(
                    [executable, "-n"],
                    input=generated.stdout,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(parsed.returncode, 0, parsed.stderr)
        self.assertIn("bash", checked)
