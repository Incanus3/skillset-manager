from tests.support import SkillsetTestCase


class InspectionTests(SkillsetTestCase):
    def test_verbose_list_prints_aligned_complete_inventory_for_both_flags(self):
        self.initialize()
        empty = self.make_set(self.root, "empty")
        skills = self.root / "skillsets" / "default" / "skills"
        self.write_skill(
            skills,
            "second-directory",
            """
            name: zeta
            description: Last declared skill
        """,
        )
        self.write_skill(
            skills,
            "first-directory",
            """
            name: alpha
            description: First declared skill
        """,
        )
        self.write_skill(
            skills,
            "malformed",
            """
            name: hidden
        """,
        )
        (skills / "ordinary-file.txt").write_text("ignored\n", encoding="utf-8")
        self.assertEqual(list((empty / "skills").iterdir()), [])

        skills_cell = "alpha, malformed [invalid: missing description], zeta"
        expected = (
            "  SKILLSET | SKILLS\n"
            "  ---------|" + "-" * (len(skills_cell) + 1) + "\n"
            f"* default  | {skills_cell}\n"
            "  empty    | (no skills)\n"
        )
        for flag in ("-v", "--verbose"):
            with self.subTest(flag=flag):
                result = self.run_cli_in_process("list", flag)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected)
                self.assertEqual(result.stderr, "")
                self.assertNotIn("\x1b", result.stdout)

    def test_verbose_list_colorizes_independent_segments_only_for_eligible_tty(self):
        self.initialize()
        self.make_set(self.root, "empty")
        skills = self.root / "skillsets/default/skills"
        self.write_skill(skills, "valid", "name: alpha\ndescription: valid")
        self.write_skill(skills, "warning", "name: warning")
        (skills / "error").mkdir()

        colored = self.run_cli_tty("list", "-v")

        self.assertEqual(colored.returncode, 0, colored.stderr)
        self.assertIn("\x1b[1mSKILLSET\x1b[0m", colored.stdout)
        self.assertIn("\x1b[2m|\x1b[0m", colored.stdout)
        self.assertRegex(colored.stdout, r"\x1b\[2m  -+\|-+\x1b\[0m")
        self.assertIn("\x1b[1m\x1b[36m*\x1b[0m ", colored.stdout)
        self.assertIn("\x1b[1m\x1b[36mdefault\x1b[0m", colored.stdout)
        self.assertIn("\x1b[36malpha\x1b[0m, error ", colored.stdout)
        self.assertIn("\x1b[31m[invalid: missing SKILL.md]\x1b[0m", colored.stdout)
        self.assertIn("\x1b[33m[invalid: missing description]\x1b[0m", colored.stdout)
        self.assertIn("\x1b[2m(no skills)\x1b[0m", colored.stdout)

        plain = self.run_cli_in_process("list", "-v")
        self.assertNotIn("\x1b", plain.stdout)

    def test_verbose_list_tty_escapes_controls_without_unapproved_sgr(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        controls = "\x1b\x7f\x9b\u202e\u2066"
        declared = f"valid{controls}name"
        directory = f"broken{controls}name"
        self.write_skill(skills, "valid", f"name: {declared}\ndescription: valid")
        (skills / directory).mkdir()

        result = self.run_cli_tty("list", "-v")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        escaped_declared = r"valid\x1b\x7f\x9b\u202e\u2066name"
        escaped_directory = r"broken\x1b\x7f\x9b\u202e\u2066name"
        self.assertIn(escaped_declared, result.stdout)
        self.assertIn(escaped_directory, result.stdout)
        self.assertIn(f"\x1b[36m{escaped_declared}\x1b[0m", result.stdout)
        self.assertIn(
            f"{escaped_directory} \x1b[31m[invalid: missing SKILL.md]\x1b[0m",
            result.stdout,
        )
        for raw in ("\x7f", "\x9b", "\u202e", "\u2066"):
            self.assertNotIn(raw, result.stdout)
        without_allowed_sgr = result.stdout
        for sgr in (
            "\x1b[0m",
            "\x1b[1m",
            "\x1b[2m",
            "\x1b[31m",
            "\x1b[33m",
            "\x1b[36m",
        ):
            without_allowed_sgr = without_allowed_sgr.replace(sgr, "")
        self.assertNotIn("\x1b", without_allowed_sgr)

    def test_verbose_list_tty_color_honors_environment_opt_outs(self):
        self.initialize()
        self.write_skill(
            self.root / "skillsets/default/skills",
            "valid",
            "name: alpha\ndescription: valid",
        )
        plain = self.run_cli_in_process("list", "-v").stdout
        for extra_environment in ({"NO_COLOR": "1"}, {"TERM": "dumb"}):
            with self.subTest(environment=extra_environment):
                result = self.run_cli_tty(
                    "list", "-v", extra_environment=extra_environment
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, plain)
                self.assertNotIn("\x1b", result.stdout)

    def test_verbose_list_caps_only_tty_separator_and_keeps_one_complete_data_line(
        self,
    ):
        self.initialize()
        declared = "a-very-long-skill-name-that-remains-complete"
        self.write_skill(
            self.root / "skillsets/default/skills",
            "valid",
            f"name: {declared}\ndescription: valid",
        )

        colored = self.run_cli_tty("list", "-v", terminal_columns=20)

        self.assertEqual(colored.returncode, 0, colored.stderr)
        self.assertEqual(
            colored.stdout.splitlines()[1],
            "\x1b[2m  ---------|--------\x1b[0m",
        )
        self.assertEqual(len(colored.stdout.splitlines()), 3)
        self.assertIn(declared, colored.stdout.splitlines()[2])

        captured = self.run_cli_in_process("list", "-v")
        self.assertEqual(captured.returncode, 0, captured.stderr)
        self.assertEqual(
            captured.stdout.splitlines()[1],
            "  ---------|" + "-" * (len(declared) + 1),
        )

    def test_verbose_list_does_not_call_an_invalid_only_set_empty(self):
        self.initialize()
        broken = self.make_set(self.root, "broken-only")
        self.write_skill(broken / "skills", "malformed", "name: hidden")

        result = self.run_cli_in_process("list", "-v")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "  broken-only | malformed [invalid: missing description]\n",
            result.stdout,
        )
        self.assertNotIn("  broken-only | (no skills)\n", result.stdout)

    def test_verbose_list_measures_wide_and_combining_skill_names_by_display_cell(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        combining = "e\u0301" * 6
        self.write_skill(skills, "combining", f"name: {combining}\ndescription: valid")
        self.write_skill(skills, "wide", "name: 界界界\ndescription: valid")

        result = self.run_cli_in_process("list", "-v")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[1], "  ---------|" + "-" * 15)
        self.assertEqual(
            result.stdout.splitlines()[2], f"* default  | {combining}, 界界界"
        )

    def test_verbose_list_visibly_escapes_declared_name_terminal_controls(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        declared = "jalapeño\x1b\x7f\u202eoutil"
        description = "résumé\x1b\x9b\u2066 text"
        self.write_skill(
            skills,
            "control-display",
            f"name: {declared}\ndescription: {description}",
        )
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("list", "--verbose")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        for raw in ("\x1b", "\x7f", "\x9b", "\u202e", "\u2066"):
            self.assertNotIn(raw, result.stdout)
        displayed = r"jalapeño\x1b\x7f\u202eoutil"
        self.assertEqual(
            result.stdout,
            "  SKILLSET | SKILLS\n"
            "  ---------|" + "-" * (len(displayed) + 1) + "\n"
            f"* default  | {displayed}\n",
        )
        self.assertIn("jalapeño", result.stdout)
        self.assertNotIn("\t", result.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_verbose_list_visibly_escapes_invalid_directory_terminal_controls(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        directory = "broken\x1b\x7f\u202ename"
        (skills / directory).mkdir()

        result = self.run_cli_in_process("list", "--verbose")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        for raw in ("\x1b", "\x7f", "\u202e"):
            self.assertNotIn(raw, result.stdout)
        self.assertIn(
            r"broken\x1b\x7f\u202ename [invalid: missing SKILL.md]",
            result.stdout,
        )

    def test_current_prints_exact_active_name_before_and_after_use(self):
        initialized = self.run_cli_in_process("init", "default")
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        self.make_set(self.root, "experiment")

        before = self.run_cli_in_process("current")
        switched = self.run_cli_in_process("use", "experiment")
        after = self.run_cli_in_process("current")

        self.assertEqual(before.returncode, 0, before.stderr)
        self.assertEqual(before.stdout, "default\n")
        self.assertEqual(before.stderr, "")
        self.assertEqual(switched.returncode, 0, switched.stderr)
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(after.stdout, "experiment\n")
        self.assertEqual(after.stderr, "")

    def test_current_escapes_unsafe_operational_errors_at_the_final_boundary(self):
        self.initialize()
        unsafe_target = "outside\x1b\u202e\u2028managed-root"
        (self.root / "active").unlink()
        (self.root / "active").symlink_to(unsafe_target)
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("current")

        self.assert_refused(result)
        self.assertEqual(result.stdout, "")
        lines = result.stderr.splitlines()
        self.assertEqual(len(lines), 1, result.stderr)
        self.assertTrue(result.stderr.endswith("\n"), result.stderr)
        self.assertTrue(lines[0].startswith("skillset: "), lines[0])
        for raw in ("\x1b", "\u202e", "\u2028"):
            self.assertNotIn(raw, result.stderr)
        for escaped in (r"\x1b", r"\u202e", r"\u2028"):
            self.assertIn(escaped, result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before)
