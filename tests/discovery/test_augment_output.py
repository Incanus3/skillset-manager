from tests.support import SkillsetTestCase


class AugmentDiscoveryOutputTests(SkillsetTestCase):
    def test_augment_skills_list_renders_plain_table_with_concise_sources_without_mutation(
        self,
    ):
        project = self.sandbox / "workspace-table-project"
        project.mkdir()
        global_skills = self.home / ".augment" / "skills"
        local_skills = project / ".agents" / "skills"
        global_skills.mkdir(parents=True)
        local_skills.mkdir(parents=True)
        self.write_skill(global_skills, "global", "name: global\ndescription: global")
        self.write_skill(local_skills, "local", "name: local\ndescription: local")
        expected = self._expected_augment_plain_table(local_skills)
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout, expected)
        header, separator, *_rows = result.stdout.splitlines()
        self.assertEqual(
            [index for index, character in enumerate(header) if character == "|"],
            [index for index, character in enumerate(separator) if character == "|"],
        )
        self.assertNotIn("\x1b", result.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def _expected_augment_plain_table(self, local_skills):
        global_directory = "~/.augment/skills/global"
        local_directory = str(local_skills / "local")
        rows = (
            ("local", "./.agents", local_directory),
            ("global", "~/.augment", global_directory),
        )
        widths = tuple(
            max(len(header), *(len(row[index]) for row in rows))
            for index, header in enumerate(("SKILL", "SOURCE", "DIRECTORY"))
        )
        header_line = " | ".join(
            header.ljust(width)
            for header, width in zip(
                ("SKILL", "SOURCE", "DIRECTORY"), widths, strict=True
            )
        )
        separator_line = "".join(
            "|" if character == "|" else "-" for character in header_line
        )
        expected = "".join(
            (
                header_line + "\n",
                separator_line + "\n",
                *(
                    " | ".join(
                        value.ljust(width)
                        for value, width in zip(row[:2], widths[:2], strict=True)
                    )
                    + " | "
                    + row[2]
                    + "\n"
                    for row in rows
                ),
            )
        )
        return expected

    def test_augment_skills_list_tty_styles_table_and_honors_color_opt_outs(self):
        project = self.sandbox / "workspace-tty-table-project"
        project.mkdir()
        global_skills = self.home / ".augment" / "skills"
        local_skills = project / ".agents" / "skills"
        global_skills.mkdir(parents=True)
        local_skills.mkdir(parents=True)
        self.write_skill(global_skills, "global", "name: global\ndescription: global")
        self.write_skill(local_skills, "local", "name: local\ndescription: local")
        plain = self.run_cli_in_process("augment", "skills", "list", cwd=project)
        colored = self.run_cli_tty("augment", "skills", "list", cwd=project)

        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(colored.returncode, 0, colored.stderr)
        self.assertIn("\x1b[1mSKILL\x1b[0m", colored.stdout)
        self.assertIn("\x1b[1mSOURCE\x1b[0m", colored.stdout)
        self.assertIn("\x1b[1mDIRECTORY\x1b[0m", colored.stdout)
        self.assertIn("\x1b[2m|\x1b[0m", colored.stdout)
        self.assertRegex(colored.stdout, r"\x1b\[2m-+\|-+\|-+\x1b\[0m")
        self.assertIn("\x1b[36mglobal\x1b[0m", colored.stdout)
        self.assertIn("\x1b[36m~/.augment\x1b[0m", colored.stdout)
        self.assertIn("\x1b[36mlocal\x1b[0m", colored.stdout)
        self.assertIn("\x1b[32m./.agents\x1b[0m", colored.stdout)

        for extra_environment in ({"NO_COLOR": "1"}, {"TERM": "dumb"}):
            with self.subTest(environment=extra_environment):
                opted_out = self.run_cli_tty(
                    "augment",
                    "skills",
                    "list",
                    cwd=project,
                    extra_environment=extra_environment,
                )

                self.assertEqual(opted_out.returncode, 0, opted_out.stderr)
                self.assertEqual(opted_out.stdout, plain.stdout)
                self.assertNotIn("\x1b", opted_out.stdout)

    def test_augment_skills_list_verbose_keeps_blocks_and_styles_first_lines(self):
        project = self.sandbox / "workspace-verbose-project"
        project.mkdir()
        global_skills = self.home / ".augment" / "skills"
        local_skills = project / ".agents" / "skills"
        global_skills.mkdir(parents=True)
        local_skills.mkdir(parents=True)
        self.write_skill(global_skills, "global", "name: global\ndescription: global")
        self.write_skill(local_skills, "local", "name: local\ndescription: local")
        local_directory = local_skills / "local"
        expected = "\n".join(
            (
                f"local [./.agents] {local_directory}",
                f"  resolved directory: {local_directory}",
                f"  resolved SKILL.md: {local_directory / 'SKILL.md'}",
                "global [~/.augment] ~/.augment/skills/global",
                f"  resolved directory: {global_skills / 'global'}",
                f"  resolved SKILL.md: {global_skills / 'global' / 'SKILL.md'}",
                "",
            )
        )
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        plain = self.run_cli_in_process(
            "augment", "skills", "list", "--verbose", cwd=project
        )
        colored = self.run_cli_tty(
            "augment", "skills", "list", "--verbose", cwd=project
        )

        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(plain.stdout, expected)
        self.assertNotIn("SKILL | SOURCE | DIRECTORY", plain.stdout)
        self.assertNotIn("|", plain.stdout)
        self.assertNotIn("\x1b", plain.stdout)
        self._assert_colored_augment_verbose_output(
            colored, global_skills / "global", local_directory
        )

        self._assert_augment_verbose_color_opt_out(project, plain)

        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def _assert_augment_verbose_color_opt_out(self, project, plain):
        for extra_environment in ({"NO_COLOR": "1"}, {"TERM": "dumb"}):
            with self.subTest(environment=extra_environment):
                opted_out = self.run_cli_tty(
                    "augment",
                    "skills",
                    "list",
                    "--verbose",
                    cwd=project,
                    extra_environment=extra_environment,
                )

                self.assertEqual(opted_out.returncode, 0, opted_out.stderr)
                self.assertEqual(opted_out.stdout, plain.stdout)
                self.assertNotIn("\x1b", opted_out.stdout)

    def _assert_colored_augment_verbose_output(
        self, colored, global_directory, local_directory
    ):
        self.assertEqual(colored.returncode, 0, colored.stderr)
        self.assertNotIn("SKILL | SOURCE | DIRECTORY", colored.stdout)
        self.assertIn(
            "\x1b[36mglobal\x1b[0m \x1b[36m[~/.augment]\x1b[0m",
            colored.stdout,
        )
        self.assertIn(
            "\x1b[36mlocal\x1b[0m \x1b[32m[./.agents]\x1b[0m",
            colored.stdout,
        )
        self.assertIn(f"  resolved directory: {global_directory}", colored.stdout)
        self.assertIn(
            f"  resolved SKILL.md: {global_directory / 'SKILL.md'}",
            colored.stdout,
        )
        self.assertIn(f"  resolved directory: {local_directory}", colored.stdout)
        self.assertIn(
            f"  resolved SKILL.md: {local_directory / 'SKILL.md'}", colored.stdout
        )

    def test_augment_skills_list_tty_caps_only_separator_at_terminal_width(self):
        project = self.sandbox / "workspace-narrow-tty-table-project"
        project.mkdir()
        global_skills = self.home / ".augment" / "skills"
        local_skills = project / ".agents" / "skills"
        global_skills.mkdir(parents=True)
        local_skills.mkdir(parents=True)
        global_name = "global-complete"
        local_name = "local-complete"
        self.write_skill(
            global_skills, global_name, "name: global\ndescription: global"
        )
        self.write_skill(local_skills, local_name, "name: local\ndescription: local")
        global_directory = f"~/.augment/skills/{global_name}"
        local_directory = str(local_skills / local_name)
        divider = "\x1b[2m|\x1b[0m"
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        colored = self.run_cli_tty(
            "augment", "skills", "list", cwd=project, terminal_columns=20
        )

        self.assertEqual(colored.returncode, 0, colored.stderr)
        lines = colored.stdout.splitlines()
        self.assertIn("\x1b[1mSKILL\x1b[0m", lines[0])
        self.assertIn("\x1b[1mSOURCE\x1b[0m", lines[0])
        self.assertIn("\x1b[1mDIRECTORY\x1b[0m", lines[0])
        self.assertEqual(lines[0].count(divider), 2)
        self.assertEqual(lines[1], "\x1b[2m----------------|---\x1b[0m")
        self.assertEqual(
            lines[2:],
            [
                (
                    f"\x1b[36m{local_name}\x1b[0m  {divider} "
                    f"\x1b[32m./.agents\x1b[0m  {divider} {local_directory}"
                ),
                (
                    f"\x1b[36m{global_name}\x1b[0m {divider} "
                    f"\x1b[36m~/.augment\x1b[0m {divider} {global_directory}"
                ),
            ],
        )
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_displays_resolved_directories_and_abbreviates_home(
        self,
    ):
        self.initialize("personal")
        project = self.sandbox / "augment-discovery-resolved-paths-project"
        project.mkdir()
        global_skills = self.home / ".augment" / "skills"
        global_skills.mkdir(parents=True)
        managed = self.write_skill(
            self.root / "skillsets" / "personal" / "skills",
            "managed",
            "name: managed\ndescription: managed",
        )
        (global_skills / "managed").symlink_to(managed, target_is_directory=True)
        self.write_skill(global_skills, "direct", "name: direct\ndescription: direct")
        external = self.sandbox / "augment-discovery-external-skill"
        self.write_skill(external, "", "name: external\ndescription: external")
        (global_skills / "external").symlink_to(external, target_is_directory=True)
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)
        before_external = self.filesystem_snapshot(external)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith("SKILL"))
        self.assertIn("SOURCE", result.stdout.splitlines()[0])
        self.assertIn("DIRECTORY", result.stdout.splitlines()[0])
        self.assertIn("external", result.stdout)
        self.assertIn(str(external), result.stdout)
        self.assertIn("managed", result.stdout)
        self.assertIn("~/.agents/skillsets/personal/skills/managed", result.stdout)
        self.assertIn("direct", result.stdout)
        self.assertIn("~/.augment/skills/direct", result.stdout)
        self.assertEqual(result.stdout.count("~/.augment"), 4)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)
        self.assertEqual(self.filesystem_snapshot(external), before_external)

    def test_augment_skills_list_orders_effective_skills_by_resolved_directory(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-ordered-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        targets = self.sandbox / "augment-discovery-ordered-targets"
        targets.mkdir()
        alpha_directory = self.write_skill(
            targets, "alpha-directory", "name: zulu\ndescription: zulu"
        )
        zulu_directory = self.write_skill(
            targets, "zulu-directory", "name: alpha\ndescription: alpha"
        )
        (skills / "zulu").symlink_to(alpha_directory, target_is_directory=True)
        (skills / "alpha").symlink_to(zulu_directory, target_is_directory=True)
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)
        before_targets = self.filesystem_snapshot(targets)

        first = self.run_cli_in_process("augment", "skills", "list", cwd=project)
        second = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout)
        self.assertLess(
            first.stdout.index(str(targets / "alpha-directory")),
            first.stdout.index(str(targets / "zulu-directory")),
        )
        self.assertIn("zulu", first.stdout)
        self.assertIn("alpha", first.stdout)
        self.assertIn("~/.augment", first.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)
        self.assertEqual(self.filesystem_snapshot(targets), before_targets)

    def test_augment_skills_list_orders_effective_skills_by_source_then_resolved_directory(
        self,
    ):
        self.initialize()
        project = self.sandbox / "z-source-ordered-project"
        project.mkdir()
        user_skills = self.home / ".claude" / "skills"
        workspace_skills = project / ".augment" / "skills"
        user_skills.mkdir(parents=True)
        workspace_skills.mkdir(parents=True)
        user_directory = self.write_skill(
            user_skills, "user", "name: user\ndescription: user"
        )
        workspace_directory = self.write_skill(
            workspace_skills, "workspace", "name: workspace\ndescription: workspace"
        )
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(str(user_directory), str(workspace_directory))
        self.assertEqual(
            result.stdout.splitlines()[2:],
            [
                f"workspace | ./.augment | {workspace_directory}",
                "user      | ~/.claude  | ~/.claude/skills/user",
            ],
        )
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_escapes_control_characters_without_mutation(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-control-character-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        directory = "line\n\x1b[31mred"
        self.write_skill(skills, directory, "name: control\ndescription: control")
        displayed = "line\\x0a\\x1b[31mred"
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        normal = self.run_cli_in_process("augment", "skills", "list", cwd=project)
        verbose = self.run_cli_in_process(
            "augment", "skills", "list", "--verbose", cwd=project
        )

        normal_directory = f"~/.augment/skills/{displayed}"
        self._assert_escaped_augment_table(normal, displayed, normal_directory)
        self.assertEqual(verbose.returncode, 0, verbose.stderr)
        self.assertEqual(
            verbose.stdout,
            "\n".join(
                (
                    f"{displayed} [~/.augment] {normal_directory}",
                    f"  resolved directory: {skills / displayed}",
                    f"  resolved SKILL.md: {skills / displayed / 'SKILL.md'}",
                    "",
                )
            ),
        )
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def _assert_escaped_augment_table(self, normal, displayed, normal_directory):
        self.assertEqual(normal.returncode, 0, normal.stderr)
        widths = (
            max(len("SKILL"), len(displayed)),
            max(len("SOURCE"), len("~/.augment")),
            max(len("DIRECTORY"), len(normal_directory)),
        )
        self.assertEqual(
            normal.stdout,
            "".join(
                (
                    " | ".join(
                        header.ljust(width)
                        for header, width in zip(
                            ("SKILL", "SOURCE", "DIRECTORY"),
                            widths,
                            strict=True,
                        )
                    )
                    + "\n",
                    "-" * (widths[0] + 1)
                    + "|"
                    + "-" * (widths[1] + 2)
                    + "|"
                    + "-" * (widths[2] + 1)
                    + "\n",
                    " | ".join(
                        value.ljust(width)
                        for value, width in zip(
                            (displayed, "~/.augment", normal_directory),
                            widths,
                            strict=True,
                        )
                    )
                    + "\n",
                )
            ),
        )
        self.assertEqual(normal.stdout.count("\n"), 3)

    def test_augment_skills_list_aligns_wide_and_combining_names_by_display_cell(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-display-width-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        combining = "e\u0301" * 6
        self.write_skill(skills, combining, "name: combining\ndescription: combining")
        self.write_skill(skills, "界界界", "name: wide\ndescription: wide")

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout,
            "SKILL  | SOURCE     | DIRECTORY               \n"
            "-------|------------|-------------------------\n"
            f"{combining} | ~/.augment | ~/.augment/skills/{combining}\n"
            "界界界 | ~/.augment | ~/.augment/skills/界界界\n",
        )

    def test_augment_skills_list_filters_resolved_winners_without_mutation(self):
        project, external = self._make_augment_discovery_scope_layout()
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        global_result = self.run_cli_in_process(
            "augment", "skills", "list", "--global", cwd=project
        )
        local_result = self.run_cli_in_process(
            "augment", "skills", "list", "--local", cwd=project
        )
        verbose = self.run_cli_in_process(
            "augment", "skills", "list", "--verbose", cwd=project
        )

        self._assert_augment_global_discovery_winners(global_result)
        self.assertEqual(local_result.returncode, 0, local_result.stderr)
        self.assertTrue(local_result.stdout.startswith("SKILL"))
        self.assertIn("SOURCE", local_result.stdout.splitlines()[0])
        self.assertIn("DIRECTORY", local_result.stdout.splitlines()[0])
        self.assertIn("local-only", local_result.stdout)
        self.assertIn("./.augment", local_result.stdout)
        self.assertIn("local-claude", local_result.stdout)
        self.assertIn("./.claude", local_result.stdout)
        self.assertIn("local-agents", local_result.stdout)
        self.assertIn("./.agents", local_result.stdout)
        self.assertNotIn("shared", local_result.stdout)
        self.assertIn("resolved directory", verbose.stdout)
        self.assertIn("resolved SKILL.md", verbose.stdout)
        self.assertIn(
            "\n".join(
                (
                    f"managed [~/.augment] {external}",
                    f"  resolved directory: {external}",
                    f"  resolved SKILL.md: {external / 'SKILL.md'}",
                )
            ),
            verbose.stdout,
        )
        self.assertNotIn("not-a-skill", verbose.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def _assert_augment_global_discovery_winners(self, global_result):
        self.assertEqual(global_result.returncode, 0, global_result.stderr)
        self.assertTrue(global_result.stdout.startswith("SKILL"))
        self.assertIn("SOURCE", global_result.stdout.splitlines()[0])
        self.assertIn("DIRECTORY", global_result.stdout.splitlines()[0])
        self.assertIn("shared", global_result.stdout)
        self.assertIn("global-only", global_result.stdout)
        self.assertIn("managed", global_result.stdout)
        self.assertIn("~/.augment", global_result.stdout)
        self.assertIn("global-claude", global_result.stdout)
        self.assertIn("~/.claude", global_result.stdout)
        self.assertIn("global-agents", global_result.stdout)
        self.assertIn("~/.agents", global_result.stdout)
        self.assertNotIn("local-only", global_result.stdout)

    def _make_augment_discovery_scope_layout(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-scope-project"
        project.mkdir()
        global_skills = self.home / ".augment" / "skills"
        local_skills = project / ".augment" / "skills"
        global_skills.mkdir(parents=True)
        local_skills.mkdir(parents=True)
        global_claude_skills = self.home / ".claude" / "skills"
        local_claude_skills = project / ".claude" / "skills"
        global_agents_skills = self.home / ".agents" / "skills"
        local_agents_skills = project / ".agents" / "skills"
        for root in (
            global_claude_skills,
            local_claude_skills,
            global_agents_skills,
            local_agents_skills,
        ):
            root.mkdir(parents=True, exist_ok=True)
        self.write_skill(
            global_skills, "shared", "name: shared\ndescription: global winner"
        )
        self.write_skill(
            global_skills, "global-only", "name: global\ndescription: global"
        )
        self.write_skill(
            local_skills, "shared", "name: shared\ndescription: local loser"
        )
        self.write_skill(local_skills, "local-only", "name: local\ndescription: local")
        self._write_claude_and_agents_discovery_skills(
            global_claude_skills,
            local_claude_skills,
            global_agents_skills,
            local_agents_skills,
        )
        external = self.sandbox / "managed-skill"
        self.write_skill(external, "", "name: managed\ndescription: managed")
        (global_skills / "managed").symlink_to(external, target_is_directory=True)
        (global_skills / "not-a-skill").mkdir()
        return project, external

    def _write_claude_and_agents_discovery_skills(
        self,
        global_claude_skills,
        local_claude_skills,
        global_agents_skills,
        local_agents_skills,
    ):
        self.write_skill(
            global_claude_skills,
            "global-claude",
            "name: global claude\ndescription: global claude",
        )
        self.write_skill(
            local_claude_skills,
            "local-claude",
            "name: local claude\ndescription: local claude",
        )
        self.write_skill(
            global_agents_skills,
            "global-agents",
            "name: global agents\ndescription: global agents",
        )
        self.write_skill(
            local_agents_skills,
            "local-agents",
            "name: local agents\ndescription: local agents",
        )

    def test_augment_skills_list_treats_missing_roots_as_empty_without_mutation(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-empty-project"
        project.mkdir()
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_refuses_uninspectable_roots_without_mutation(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-error-project"
        project.mkdir()
        root = self.home / ".augment" / "skills"
        root.parent.mkdir()
        root.write_text("not a directory\n")
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assert_refused(result)
        self.assertIn("could not inspect Auggie skill root", result.stderr)
        self.assertIn(str(root), result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)
