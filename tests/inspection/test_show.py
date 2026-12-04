from tests.support import SkillsetTestCase


class ShowTests(SkillsetTestCase):
    def show_rows(self, output):
        lines = output.splitlines()
        self.assertGreaterEqual(len(lines), 2, output)
        self.assertIn("|", lines[0])
        return [
            tuple(cell.strip() for cell in line.split("|", 1)) for line in lines[2:]
        ]

    def assert_invalid_show_entry(self, output, directory, category):
        matches = [row for row in self.show_rows(output) if row[0] == directory]
        self.assertEqual(len(matches), 1, (directory, output))
        self.assertIn(category.lower(), matches[0][1].lower())

    def test_show_empty_set_prints_explanatory_message(self):
        self.initialize()

        result = self.run_cli_in_process("show")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "No skills installed.\n")
        self.assertEqual(result.stderr, "")

    def test_show_defaults_to_active_set_and_explicit_name_overrides_it(self):
        self.initialize("default")
        alternate = self.make_set(self.root, "alternate")
        self.write_skill(
            self.root / "skillsets/default/skills",
            "alpha",
            "name: alpha\ndescription: active",
        )
        self.write_skill(
            alternate / "skills", "beta", "name: beta\ndescription: explicit"
        )

        active = self.run_cli_in_process("show")
        explicit = self.run_cli_in_process("show", "alternate")
        switched = self.run_cli_in_process("use", "alternate")
        new_active = self.run_cli_in_process("show")

        self.assertIn("alpha", active.stdout)
        self.assertNotIn("beta", active.stdout)
        self.assertIn("beta", explicit.stdout)
        self.assertNotIn("alpha", explicit.stdout)
        self.assertEqual(switched.returncode, 0, switched.stderr)
        self.assertIn("beta", new_active.stdout)
        self.assertNotIn("alpha", new_active.stdout)

    def test_show_help_marks_name_as_optional(self):
        result = self.run_cli_in_process("show", "--help")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"usage: skillset show \[-h\] \[name\]")

    def test_show_prints_borderless_table_with_aligned_inner_delimiter(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        self.write_skill(skills, "short", "name: alpha\ndescription: Short")
        self.write_skill(
            skills, "long", "name: longer-name\ndescription: Longer description"
        )

        result = self.run_cli_in_process("show")

        self.assertEqual(
            result.stdout,
            "SKILL       | DESCRIPTION\n"
            "------------|-------------------\n"
            "alpha       | Short\n"
            "longer-name | Longer description\n",
        )
        self.assertNotIn("\x1b", result.stdout)

    def test_show_caps_only_tty_separator_to_terminal_width(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        description = (
            "This complete description remains unchanged past the terminal width."
        )
        self.write_skill(skills, "valid", f"name: alpha\ndescription: {description}")

        colored = self.run_cli_tty("show", terminal_columns=20)

        self.assertEqual(colored.returncode, 0, colored.stderr)
        colored_separator = colored.stdout.splitlines()[1]
        self.assertEqual(colored_separator, "\x1b[2m------|-------------\x1b[0m")
        self.assertIn(description, colored.stdout)

        for extra_environment in ({"NO_COLOR": "1"}, {"TERM": "dumb"}):
            with self.subTest(environment=extra_environment):
                plain_tty = self.run_cli_tty(
                    "show",
                    extra_environment=extra_environment,
                    terminal_columns=20,
                )

                self.assertEqual(plain_tty.returncode, 0, plain_tty.stderr)
                self.assertEqual(
                    plain_tty.stdout.splitlines()[1], "------|-------------"
                )
                self.assertNotIn("\x1b", plain_tty.stdout)
                self.assertIn(description, plain_tty.stdout)

        captured = self.run_cli_in_process("show")

        self.assertEqual(captured.returncode, 0, captured.stderr)
        self.assertEqual(
            captured.stdout.splitlines()[1], "------|" + "-" * (len(description) + 1)
        )
        self.assertIn(description, captured.stdout)

    def test_show_colorizes_only_eligible_tty_output(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        self.write_skill(skills, "valid", "name: alpha\ndescription: valid")
        self.write_skill(skills, "warning", "name: warning")
        (skills / "error").mkdir()

        colored = self.run_cli_tty("show")

        self.assertEqual(colored.returncode, 0, colored.stderr)
        self.assertIn("\x1b[1mSKILL\x1b[0m", colored.stdout)
        self.assertIn("\x1b[2m|\x1b[0m", colored.stdout)
        self.assertRegex(colored.stdout, r"\x1b\[2m-+\|-+\x1b\[0m")
        self.assertIn("\x1b[36malpha\x1b[0m", colored.stdout)
        self.assertIn("\x1b[33m[invalid: missing description]\x1b[0m", colored.stdout)
        self.assertIn("\x1b[31m[invalid: missing SKILL.md]\x1b[0m", colored.stdout)

        plain = self.run_cli_in_process("show")

        self.assertNotIn("\x1b", plain.stdout)

    def test_show_tty_color_honors_environment_opt_outs(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        self.write_skill(skills, "valid", "name: alpha\ndescription: valid")
        colored = self.run_cli_tty("show")
        plain = self.run_cli_in_process("show").stdout

        self.assertEqual(colored.returncode, 0, colored.stderr)
        self.assertIn("\x1b[36malpha\x1b[0m", colored.stdout)

        for extra_environment in ({"NO_COLOR": "1"}, {"TERM": "dumb"}):
            with self.subTest(environment=extra_environment):
                result = self.run_cli_tty("show", extra_environment=extra_environment)

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, plain)
                self.assertNotIn("\x1b", result.stdout)

    def test_show_dims_empty_tty_message(self):
        self.initialize()

        result = self.run_cli_tty("show")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "\x1b[2mNo skills installed.\x1b[0m\n")

    def test_show_sanitizes_terminal_controls_before_tty_styling(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        declared = "unsafe\x1b]8;;https://example.invalid\x07name"
        self.write_skill(skills, "unsafe", f"name: {declared}\ndescription: controlled")

        result = self.run_cli_tty("show")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("\x1b]8;;", result.stdout)
        self.assertIn(
            "\x1b[36m"
            r"unsafe\x1b]8;;https://example.invalid\x07name"
            "\x1b[0m",
            result.stdout,
        )

    def test_show_aligns_common_wide_and_combining_skill_names(self):
        self.initialize()
        skills = self.root / "skillsets/default/skills"
        self.write_skill(skills, "wide", "name: 界界界\ndescription: wide")
        combining = "e\u0301" * 6
        self.write_skill(
            skills,
            "combining",
            f"name: {combining}\ndescription: combining",
        )

        result = self.run_cli_in_process("show")

        self.assertEqual(
            result.stdout,
            "SKILL  | DESCRIPTION\n"
            "-------|------------\n"
            f"{combining} | combining\n"
            "界界界 | wide\n",
        )

    def test_show_parses_supported_frontmatter_scalars_and_normalizes_descriptions(
        self,
    ):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        self._write_supported_frontmatter_examples(skills)

        result = self.run_cli_in_process("show", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.show_rows(result.stdout),
            [
                ("alpha", "plain description"),
                ("comments", "plain value"),
                ("double", 'first second "quoted" and \\ slash'),
                ("folded", "folded line next line"),
                ("literal", "first line second line"),
                ("multi-double", "first double line second line"),
                ("multi-plain", "first plain line second plain line"),
                ("multi-single", "first single line second single line"),
                ("o'brien", "single 'quoted' description"),
                ("quoted-comment", "kept # hash"),
            ],
        )
        self.assertEqual(result.stderr, "")

    def _write_supported_frontmatter_examples(self, skills):
        self.write_skill(
            skills,
            "plain-directory",
            """
            name: alpha
            description: plain description
            extra-key: [ignored, collection]
        """,
            body="Body content is ignored, even with name: misleading.\n",
        )
        self.write_skill(
            skills,
            "single-directory",
            """
            name: 'o''brien'
            description: 'single ''quoted'' description'
        """,
        )
        self.write_skill(
            skills,
            "double-directory",
            r"""
            name: "double"
            description: "first\nsecond\t\"quoted\" and \\ slash"
        """,
        )
        self.write_skill(
            skills,
            "literal-directory",
            """
            name: |
              literal
            description: |
              first line
              second   line
        """,
        )
        self.write_skill(
            skills,
            "folded-directory",
            """
            name: >
              folded
            description: >-
              folded line
              next   line
        """,
        )
        self._write_multiline_frontmatter_examples(skills)

    def _write_multiline_frontmatter_examples(self, skills):
        self.write_skill(
            skills,
            "multiline-plain-directory",
            """
            name: multi-plain
            description: first plain line
              second plain line
        """,
        )
        self.write_skill(
            skills,
            "multiline-single-directory",
            """
            name: 'multi-single'
            description: 'first single line
              second single line'
        """,
        )
        self.write_skill(
            skills,
            "multiline-double-directory",
            r"""
            name: "multi-double"
            description: "first double line
              second\nline"
        """,
        )
        self.write_skill(
            skills,
            "comments-directory",
            """
            name: comments # ignored name comment
            description: plain value # ignored description comment
        """,
        )
        self.write_skill(
            skills,
            "quoted-comment-directory",
            """
            name: "quoted-comment" # ignored trailing comment
            description: "kept # hash" # ignored trailing comment
        """,
        )

    def test_show_visibly_escapes_metadata_terminal_controls(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        declared = "café\x1b\x7f\u202eoutil"
        description = "naïve\x1b\x9b\u2066 texte"
        self.write_skill(
            skills,
            "control-display",
            f"name: {declared}\ndescription: {description}",
        )
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("show", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        for raw in ("\x1b", "\x7f", "\x9b", "\u202e", "\u2066"):
            self.assertNotIn(raw, result.stdout)
        self.assertEqual(
            self.show_rows(result.stdout),
            [(r"café\x1b\x7f\u202eoutil", r"naïve\x1b\x9b\u2066 texte")],
        )
        self.assertIn("café", result.stdout)
        self.assertIn("naïve", result.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_show_visibly_escapes_invalid_directory_terminal_controls(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        unsafe_directory = "café\x1b\u2028outil"
        (skills / unsafe_directory).mkdir()
        before = self.filesystem_snapshot(self.home)

        result = self.run_cli_in_process("show", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        for raw in ("\x1b", "\u2028"):
            self.assertNotIn(raw, result.stdout)
        self.assertEqual(
            self.show_rows(result.stdout),
            [(r"café\x1b\u2028outil", "[invalid: missing SKILL.md]")],
        )
        self.assertIn("café", result.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before)

    def test_show_reports_malformed_frontmatter_without_hiding_valid_siblings(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        invalid = self._write_malformed_frontmatter_examples(skills)

        result = self.run_cli_in_process("show", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            ("valid-sibling", "remains visible"), self.show_rows(result.stdout)
        )
        for directory, (_contents, category) in invalid.items():
            with self.subTest(directory=directory):
                self.assert_invalid_show_entry(result.stdout, directory, category)
        displayed = [row[0] for row in self.show_rows(result.stdout)]
        self.assertEqual(displayed, sorted(displayed))

    def _write_malformed_frontmatter_examples(self, skills):
        invalid = {
            "alias-value": ("name: alias\ndescription: *shared\n", "unsupported"),
            "anchor-value": ("name: anchor\ndescription: &mark value\n", "unsupported"),
            "collection-value": (
                "name: collection\ndescription: [one, two]\n",
                "unsupported",
            ),
            "duplicate-description": (
                "name: duplicate-description\ndescription: first\ndescription: second\n",
                "duplicate",
            ),
            "duplicate-name": (
                "name: first\nname: second\ndescription: duplicate name\n",
                "duplicate",
            ),
            "empty-description": (
                "name: empty-description\ndescription: ''\n",
                "empty",
            ),
            "empty-name": ("name:\ndescription: empty name\n", "empty"),
            "escaped-surrogate": (
                'name: escaped-surrogate\ndescription: "\\uD800"\n',
                "unicode",
            ),
            "missing-description": ("name: missing-description\n", "missing"),
            "missing-name": ("description: missing name\n", "missing"),
            "nested-targets": (
                "metadata:\n  name: nested\n  description: not top level\n",
                "missing",
            ),
            "tag-value": ("name: tag\ndescription: !text tagged\n", "unsupported"),
            "unterminated-double": (
                'name: unterminated-double\ndescription: "not closed\n',
                "unterminated",
            ),
            "unterminated-single": (
                "name: unterminated-single\ndescription: 'not closed\n",
                "unterminated",
            ),
        }
        for directory, (metadata, _category) in invalid.items():
            self.write_skill(skills, directory, metadata)

        self._write_invalid_skill_files(skills, invalid)
        self.write_skill(
            skills,
            "valid-sibling-directory",
            """
            name: valid-sibling
            description: remains visible
        """,
        )
        return invalid

    def _write_invalid_skill_files(self, skills, invalid):
        for directory, contents in {
            "malformed-delimiter": "----\nname: bad\ndescription: bad\n---\n",
            "missing-closing": "---\nname: bad\ndescription: bad\n",
            "no-delimiters": "name: bad\ndescription: bad\n",
        }.items():
            skill = skills / directory
            skill.mkdir()
            (skill / "SKILL.md").write_text(contents, encoding="utf-8")
            invalid[directory] = (contents, "frontmatter")

        invalid_utf = skills / "invalid-utf"
        invalid_utf.mkdir()
        invalid_utf.joinpath("SKILL.md").write_bytes(
            b"---\nname: invalid-utf\ndescription: \xff\n---\n"
        )
        invalid["invalid-utf"] = ("", "utf")
        (skills / "missing-skill-file").mkdir()
        invalid["missing-skill-file"] = ("", "missing")

    def test_show_ignores_regular_files_and_never_follows_direct_skill_symlinks(self):
        self.initialize()
        skills = self.root / "skillsets" / "default" / "skills"
        (skills / "ordinary-file").write_text("not a skill\n", encoding="utf-8")
        (skills / "missing-skill-file").mkdir()
        self.write_skill(
            skills,
            "valid-directory",
            """
            name: valid
            description: direct real directory
        """,
        )
        external = self.home / "external-skill"
        external.mkdir()
        external.joinpath("SKILL.md").write_text(
            "---\nname: external-secret\ndescription: must not be read\n---\n",
            encoding="utf-8",
        )
        (skills / "linked-directory").symlink_to(external, target_is_directory=True)
        linked_file = skills / "linked-skill-file"
        linked_file.mkdir()
        linked_file.joinpath("SKILL.md").symlink_to(external / "SKILL.md")

        result = self.run_cli_in_process("show", "default")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(("valid", "direct real directory"), self.show_rows(result.stdout))
        self.assertNotIn("ordinary-file", result.stdout)
        self.assertNotIn("external-secret", result.stdout)
        self.assert_invalid_show_entry(result.stdout, "missing-skill-file", "missing")
        self.assert_invalid_show_entry(result.stdout, "linked-directory", "unsupported")
        self.assert_invalid_show_entry(
            result.stdout, "linked-skill-file", "unsupported"
        )

    def test_show_rejects_missing_and_invalid_set_names(self):
        self.initialize()
        before = self.filesystem_snapshot(self.home)

        missing = self.run_cli_in_process("show", "missing")
        self.assert_refused(missing)
        for name in ("../escape", "Upper", ".hidden", "two words"):
            with self.subTest(name=name):
                result = self.run_cli_in_process("show", name)
                self.assert_refused(result)

        self.assertEqual(self.filesystem_snapshot(self.home), before)
