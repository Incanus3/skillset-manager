import os
import re
import shutil
import subprocess

from tests.support import REPOSITORY_ROOT, SkillsetTestCase


class FishCompletionTests(SkillsetTestCase):
    def test_fish_completion_is_contextual_and_uses_managed_names(self):
        fish = shutil.which("fish")
        if fish is None:
            self.skipTest("fish is not installed")
        self.initialize()
        self.make_set(self.root, "demo")
        generated = self.run_cli("completions", "fish")
        script = self.sandbox / "skillset.fish"
        script.write_text(generated.stdout, encoding="utf-8")
        completion_option_cases = self._fish_completion_option_cases()
        stub_environment, real_environment = self._fish_completion_environments()

        project_cases = self._fish_project_completion_cases()
        static_commandlines = (
            "skillset sh",
            "skillset use d",
            "skillset create --from d",
            "skillset rename default n",
            "skillset skills l",
            "skillset codex ",
            "skillset codex e",
            "skillset codex enable d",
            "skillset codex list --v",
            "skillset claude e",
            "skillset claude enable d",
            "skillset claude list --v",
            "skillset augment ",
            "skillset augment e",
            "skillset augment disable --global d",
            "skillset augment enable --l",
            "skillset augment list --v",
            "skillset augment list --g",
            "skillset augment list --l",
            "skillset augment skills ",
            "skillset augment skills l",
            "skillset augment skills list --v",
            "skillset augment skills list ",
            *completion_option_cases,
            *project_cases,
        )
        static_candidates = self._fish_batch_candidates(
            fish, script, static_commandlines, stub_environment
        )
        real_candidates = self._fish_batch_candidates(
            fish, script, ("skillset augment enable --local d",), real_environment
        )

        self._assert_fish_completion_candidates(
            static_candidates,
            real_candidates,
            generated,
            project_cases,
            completion_option_cases,
        )

    def _fish_completion_environments(self):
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
            extra={"PATH": f"{REPOSITORY_ROOT / 'bin'}:{os.environ.get('PATH', '')}"}
        )
        return stub_environment, real_environment

    def _fish_completion_option_cases(self):
        completion_option_cases = {
            "skillset ": ("-h", "--help"),
            "skillset init ": ("-h", "--help"),
            "skillset create ": ("-h", "--help", "-f", "--from", "--manual", "--use"),
            "skillset use ": ("-h", "--help"),
            "skillset rename ": ("-h", "--help"),
            "skillset remove ": ("-h", "--help", "--yes"),
            "skillset list ": ("-h", "--help", "-v", "--verbose"),
            "skillset codex ": ("-h", "--help"),
            "skillset codex enable ": (
                "-h",
                "--help",
                "-g",
                "--global",
                "-l",
                "--local",
                "--project",
            ),
            "skillset codex disable ": (
                "-h",
                "--help",
                "-g",
                "--global",
                "-l",
                "--local",
                "--project",
            ),
            "skillset codex list ": (
                "-h",
                "--help",
                "-v",
                "--verbose",
                "-g",
                "--global",
                "-l",
                "--local",
                "--project",
            ),
            "skillset claude ": ("-h", "--help"),
            "skillset claude enable ": (
                "-h",
                "--help",
                "-g",
                "--global",
                "-l",
                "--local",
            ),
            "skillset claude disable ": (
                "-h",
                "--help",
                "-g",
                "--global",
                "-l",
                "--local",
            ),
            "skillset claude list ": (
                "-h",
                "--help",
                "-v",
                "--verbose",
                "-g",
                "--global",
                "-l",
                "--local",
            ),
            "skillset augment ": ("-h", "--help"),
            "skillset augment enable ": (
                "-h",
                "--help",
                "-g",
                "--global",
                "-l",
                "--local",
            ),
            "skillset augment disable ": (
                "-h",
                "--help",
                "-g",
                "--global",
                "-l",
                "--local",
            ),
            "skillset augment list ": (
                "-h",
                "--help",
                "-v",
                "--verbose",
                "-g",
                "--global",
                "-l",
                "--local",
            ),
            "skillset augment skills ": ("-h", "--help"),
            "skillset augment skills list ": (
                "-h",
                "--help",
                "-v",
                "--verbose",
                "-g",
                "--global",
                "-l",
                "--local",
            ),
            "skillset current ": ("-h", "--help"),
            "skillset show ": ("-h", "--help"),
            "skillset doctor ": ("-h", "--help", "--fix"),
            "skillset completions ": ("-h", "--help"),
        }
        return completion_option_cases

    def _fish_batch_candidates(self, fish, script, commandlines, environment):
        driver = r"""source $argv[1]
while read --local commandline
    printf '\x1eBEGIN\x1e\n'
    complete -C "$commandline"
    printf '\x1eEND\x1e\n'
end"""
        result = subprocess.run(
            [fish, "-c", driver, str(script)],
            env=environment,
            input="\n".join(commandlines) + "\n",
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        frame = re.compile(r"\x1eBEGIN\x1e\n(.*?)\x1eEND\x1e\n", re.DOTALL)
        outputs = frame.findall(result.stdout)
        self.assertEqual(frame.sub("", result.stdout), "", result.stdout)
        self.assertEqual(len(outputs), len(commandlines), result.stdout)
        return {
            commandline: [line.split("\t", 1)[0] for line in output.splitlines()]
            for commandline, output in zip(commandlines, outputs, strict=True)
        }

    def _fish_project_completion_cases(self):
        project_cases = {}
        for command in ("enable", "disable", "list"):
            project_cases[f"skillset codex {command} --p"] = ["--project"]
            if command != "list":
                project_cases[f"skillset codex {command} default --p"] = ["--project"]
                project_cases[f"skillset codex {command} --project d"] = [
                    "default",
                    "demo",
                ]
                project_cases[f"skillset codex {command} -- --p"] = []
                project_cases[f"skillset codex {command} --project -- d"] = [
                    "default",
                    "demo",
                ]
            for scope in ("--project", "--global", "--local", "-g", "-l"):
                project_cases[f"skillset codex {command} {scope} --"] = (
                    ["--help", "--verbose"] if command == "list" else ["--help"]
                )
                if command != "list":
                    project_cases[f"skillset codex {command} default {scope} --"] = [
                        "--help"
                    ]
        for command in ("enable", "disable", "list"):
            project_cases[f"skillset claude {command} --p"] = ["--project"]
            project_cases[f"skillset claude {command} --local --p"] = ["--help"]
            project_cases[f"skillset augment {command} --p"] = ["--help"]
        project_cases["skillset claude enable --project d"] = ["default", "demo"]
        project_cases["skillset _project"] = []
        return project_cases

    def _assert_fish_completion_candidates(
        self,
        static_candidates,
        real_candidates,
        generated,
        project_cases,
        completion_option_cases,
    ):
        self.assertIn("show", static_candidates["skillset sh"])
        self.assertEqual(static_candidates["skillset use d"], ["default", "demo"])
        self.assertEqual(
            static_candidates["skillset create --from d"], ["default", "demo"]
        )
        self.assertIn("commandline -xpc", generated.stdout)
        self.assertNotIn("commandline -opc", generated.stdout)
        self.assertEqual(static_candidates["skillset rename default n"], [])
        self.assertEqual(static_candidates["skillset skills l"], [])
        self.assertEqual(
            static_candidates["skillset codex "],
            ["disable", "enable", "list", "-h", "--help"],
        )
        self.assertEqual(static_candidates["skillset codex e"], ["enable"])
        self.assertEqual(
            static_candidates["skillset codex enable d"], ["default", "demo"]
        )
        self.assertEqual(static_candidates["skillset codex list --v"], ["--verbose"])
        self.assertEqual(static_candidates["skillset claude e"], ["enable"])
        self.assertEqual(
            static_candidates["skillset claude enable d"], ["default", "demo"]
        )
        self.assertEqual(static_candidates["skillset claude list --v"], ["--verbose"])
        self.assertEqual(
            static_candidates["skillset augment "],
            ["disable", "enable", "list", "skills", "-h", "--help"],
        )
        self.assertEqual(static_candidates["skillset augment e"], ["enable"])
        self.assertEqual(
            real_candidates["skillset augment enable --local d"], ["default", "demo"]
        )
        self.assertEqual(
            static_candidates["skillset augment disable --global d"],
            ["default", "demo"],
        )
        self.assertEqual(static_candidates["skillset augment enable --l"], ["--local"])
        self.assertEqual(static_candidates["skillset augment list --v"], ["--verbose"])
        self.assertEqual(static_candidates["skillset augment list --g"], ["--global"])
        self.assertEqual(static_candidates["skillset augment list --l"], ["--local"])
        self.assertEqual(
            static_candidates["skillset augment skills "], ["list", "-h", "--help"]
        )
        self.assertEqual(static_candidates["skillset augment skills l"], ["list"])
        self.assertEqual(
            static_candidates["skillset augment skills list --v"], ["--verbose"]
        )
        self.assertEqual(
            set(static_candidates["skillset augment skills list "]),
            {"-h", "--help", "-v", "--verbose", "-g", "--global", "-l", "--local"},
        )

        self._assert_fish_project_completion_options(
            static_candidates, project_cases, completion_option_cases
        )

    def _assert_fish_project_completion_options(
        self, static_candidates, project_cases, completion_option_cases
    ):
        for commandline, expected in project_cases.items():
            with self.subTest(commandline=commandline):
                self.assertEqual(static_candidates[commandline], expected)

        for commandline, options in completion_option_cases.items():
            with self.subTest(commandline=commandline):
                self.assertTrue(set(options).issubset(static_candidates[commandline]))
