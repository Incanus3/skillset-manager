import os
import stat
import subprocess
from pathlib import Path

from tests.support import SkillsetTestCase


class AugmentDiscoveryTests(SkillsetTestCase):
    def test_augment_skills_list_gives_each_higher_root_precedence_over_every_lower_root(
        self,
    ):
        for winner_index in range(6):
            with self.subTest(winner_index=winner_index):
                home, project, roots = self._make_augment_precedence_layout(
                    winner_index
                )
                before_home = self.filesystem_snapshot(home)
                before_project = self.filesystem_snapshot(project)

                result = self.run_cli_in_process(
                    "augment", "skills", "list", home=home, cwd=project
                )

                winner_label, winner_root = roots[winner_index]
                winner_directory = (winner_root / "shared").resolve()
                if winner_label.startswith("User/"):
                    winner_directory = Path("~") / winner_directory.relative_to(home)
                source = (
                    f"~/{winner_label.removeprefix('User/')}"
                    if winner_label.startswith("User/")
                    else f"./{winner_label.removeprefix('Workspace/')}"
                )
                source_width = max(len("SOURCE"), len(source))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.startswith("SKILL"))
                self.assertIn("SOURCE", result.stdout.splitlines()[0])
                self.assertIn("DIRECTORY", result.stdout.splitlines()[0])
                rows = result.stdout.splitlines()[2:]
                self.assertEqual(
                    rows,
                    [f"shared | {source.ljust(source_width)} | {winner_directory}"],
                )
                for lower_label, lower_root in roots[winner_index + 1 :]:
                    lower_directory = (lower_root / "shared").resolve()
                    if lower_label.startswith("User/"):
                        lower_directory = Path("~") / lower_directory.relative_to(home)
                    self.assertNotIn(str(lower_directory), result.stdout)
                self.assertEqual(self.filesystem_snapshot(home), before_home)
                self.assertEqual(self.filesystem_snapshot(project), before_project)

    def _make_augment_precedence_layout(self, winner_index):
        home = self.new_home(f"augment-precedence-home-{winner_index}")
        managed_root = self.make_managed_layout(home)
        (managed_root / ".skillset.lock").touch()
        project = self.sandbox / f"augment-precedence-project-{winner_index}"
        project.mkdir()
        roots = (
            ("User/.augment", home / ".augment" / "skills"),
            ("Workspace/.augment", project / ".augment" / "skills"),
            ("User/.claude", home / ".claude" / "skills"),
            ("Workspace/.claude", project / ".claude" / "skills"),
            ("User/.agents", home / ".agents" / "skills"),
            ("Workspace/.agents", project / ".agents" / "skills"),
        )
        for _label, root in roots[winner_index:]:
            root.mkdir(parents=True, exist_ok=True)
            self.write_skill(
                root,
                "shared",
                "name: shared\ndescription: precedence candidate",
            )
        return home, project, roots

    def test_augment_skills_list_ignores_direct_files_and_incomplete_directories(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-ignored-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        (skills / "ordinary-file").write_text("not a skill\n", encoding="utf-8")
        (skills / "missing-skill-file").mkdir()
        self.write_skill(skills, "valid", "name: valid\ndescription: valid")
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        directory = "~/.augment/skills/valid"
        self.assertEqual(
            result.stdout,
            "".join(
                (
                    "SKILL | SOURCE     | " + "DIRECTORY".ljust(len(directory)) + "\n",
                    "------|------------|" + "-" * (len(directory) + 1) + "\n",
                    f"valid | ~/.augment | {directory}\n",
                )
            ),
        )
        self.assertNotIn("ordinary-file", result.stdout)
        self.assertNotIn("missing-skill-file", result.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_reports_dangling_candidate_symlinks(self):
        self.initialize()
        project = self.sandbox / "augment-discovery-dangling-candidate-project"
        project.mkdir()
        skills = self.home / ".claude" / "skills"
        skills.mkdir(parents=True)
        (skills / "missing").symlink_to(self.sandbox / "missing-skill")
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)
        tty = self.run_cli_tty("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        directory = "[broken: missing target] ~/.claude/skills/missing"
        self.assertEqual(
            result.stdout,
            "".join(
                (
                    "SKILL".ljust(len("missing"))
                    + " | SOURCE".ljust(len(" | ~/.claude"))
                    + " | "
                    + "DIRECTORY".ljust(len(directory))
                    + "\n",
                    "-" * (len("missing") + 1)
                    + "|"
                    + "-" * (len("~/.claude") + 2)
                    + "|"
                    + "-" * (len(directory) + 1)
                    + "\n",
                    f"missing | ~/.claude | {directory}\n",
                )
            ),
        )
        self.assertEqual(tty.returncode, 0, tty.stderr)
        self.assertIn("\x1b[31mmissing\x1b[0m", tty.stdout)
        self.assertIn(f"\x1b[31m{directory}\x1b[0m", tty.stdout)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_reports_candidate_inspection_failures_without_mutation(
        self,
    ):
        self.initialize()
        project = self.sandbox / "augment-discovery-candidate-failure-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        candidate = self.write_skill(
            skills, "candidate", "name: candidate\ndescription: candidate"
        )
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)
        targets = (candidate, candidate / "SKILL.md")

        for target in targets:
            with self.subTest(target=target):
                fault = self.fault_environment(
                    f"""
                    import errno
                    import os
                    from pathlib import Path
                    target = {str(target)!r}
                    original_stat = Path.stat
                    def refuse_candidate_stat(path, *args, **kwargs):
                        if os.fsdecode(os.fspath(path)) == target:
                            raise PermissionError(
                                errno.EACCES, os.strerror(errno.EACCES), target
                            )
                        return original_stat(path, *args, **kwargs)
                    Path.stat = refuse_candidate_stat
                    """
                )

                result = self.run_cli(
                    "augment",
                    "skills",
                    "list",
                    cwd=project,
                    extra_environment=fault,
                )

                self.assert_refused(result)
                self.assertIn("could not inspect Auggie skill candidate", result.stderr)
                self.assertIn(str(target), result.stderr)
                self.assertEqual(self.filesystem_snapshot(self.home), before_home)
                self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_reports_root_enumeration_failures_without_mutation(
        self,
    ):
        self.initialize()
        project = self.sandbox / "augment-discovery-root-failure-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        self.write_skill(skills, "candidate", "name: candidate\ndescription: candidate")
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)
        fault = self.fault_environment(
            f"""
            import errno
            import os
            from pathlib import Path
            root = {str(skills)!r}
            original_iterdir = Path.iterdir
            def refuse_root_enumeration(path, *args, **kwargs):
                if os.fsdecode(os.fspath(path)) == root:
                    raise PermissionError(
                        errno.EACCES, os.strerror(errno.EACCES), root
                    )
                return original_iterdir(path, *args, **kwargs)
            Path.iterdir = refuse_root_enumeration
            """
        )

        result = self.run_cli(
            "augment",
            "skills",
            "list",
            cwd=project,
            extra_environment=fault,
        )

        self.assert_refused(result)
        self.assertIn("could not inspect Auggie skill root", result.stderr)
        self.assertIn(str(skills), result.stderr)
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_discovers_skills_without_a_managed_layout(self):
        project = self.sandbox / "augment-discovery-pristine-managed-layout-project"
        project.mkdir()
        skills = self.home / ".augment" / "skills"
        skills.mkdir(parents=True)
        self.write_skill(skills, "external", "name: external\ndescription: external")
        before_home = self.filesystem_snapshot(self.home)
        before_project = self.filesystem_snapshot(project)

        result = self.run_cli_in_process("augment", "skills", "list", cwd=project)

        self.assertEqual(result.returncode, 0, result.stderr)
        directory = "~/.augment/skills/external"
        self.assertEqual(
            result.stdout,
            "".join(
                (
                    "SKILL    | SOURCE     | "
                    + "DIRECTORY".ljust(len(directory))
                    + "\n",
                    "---------|------------|" + "-" * (len(directory) + 1) + "\n",
                    f"external | ~/.augment | {directory}\n",
                )
            ),
        )
        self.assertFalse(self.root.exists())
        self.assertFalse((self.root / ".skillset.lock").exists())
        self.assertEqual(self.filesystem_snapshot(self.home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)

    def test_augment_skills_list_falls_back_from_unavailable_managed_locks_without_mutation(
        self,
    ):
        cases = (
            "missing-lock",
            "root-symlink",
            "lock-symlink",
            "lock-directory",
            "managed-root-open-error",
            "lock-open-error",
            "lock-fstat-error",
            "lock-flock-error",
        )
        for index, case in enumerate(cases):
            with self.subTest(case=case):
                home, project, root, external_root = (
                    self._make_unavailable_augment_lock_layout(index, case)
                )
                fault = self._unavailable_augment_lock_fault(root, case)
                before_home = self.filesystem_snapshot(home)
                before_project = self.filesystem_snapshot(project)
                before_external = (
                    self.filesystem_snapshot(external_root)
                    if external_root is not None
                    else None
                )

                result = self.run_cli(
                    "augment",
                    "skills",
                    "list",
                    home=home,
                    cwd=project,
                    extra_environment=fault,
                )

                self._assert_augment_lock_fallback_output(result)
                self._assert_augment_fallback_lock_shape(root, case)
                self.assertEqual(self.filesystem_snapshot(home), before_home)
                self.assertEqual(self.filesystem_snapshot(project), before_project)
                if external_root is not None:
                    self.assertEqual(
                        self.filesystem_snapshot(external_root), before_external
                    )

    def _assert_augment_fallback_lock_shape(self, root, case):
        if case in {
            "missing-lock",
            "root-symlink",
            "managed-root-open-error",
        }:
            self.assertFalse(os.path.lexists(root / ".skillset.lock"))
        elif case == "lock-symlink":
            self.assertTrue((root / ".skillset.lock").is_symlink())
        elif case == "lock-directory":
            self.assertTrue((root / ".skillset.lock").is_dir())
        else:
            self.assertTrue((root / ".skillset.lock").is_file())

    def _assert_augment_lock_fallback_output(self, result):
        directory = "~/.augment/skills/external"
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            result.stdout,
            "".join(
                (
                    "SKILL    | SOURCE     | "
                    + "DIRECTORY".ljust(len(directory))
                    + "\n",
                    "---------|------------|" + "-" * (len(directory) + 1) + "\n",
                    f"external | ~/.augment | {directory}\n",
                )
            ),
        )

    def _make_unavailable_augment_lock_layout(self, index, case):
        home = self.new_home(f"augment-discovery-lock-fallback-{index}")
        project = self.sandbox / f"augment-discovery-lock-fallback-project-{index}"
        project.mkdir()
        root = home / ".agents"
        external_root = None
        if case == "root-symlink":
            external_root = self.sandbox / f"augment-discovery-external-root-{index}"
            external_root.mkdir()
            root.symlink_to(external_root, target_is_directory=True)
        else:
            root.mkdir()
            lock_path = root / ".skillset.lock"
            if case == "lock-symlink":
                lock_path.symlink_to("missing-advisory-lock")
            elif case == "lock-directory":
                lock_path.mkdir()
            elif case in {
                "lock-open-error",
                "lock-fstat-error",
                "lock-flock-error",
            }:
                lock_path.touch()

        skills = home / ".augment" / "skills"
        skills.mkdir(parents=True)
        self.write_skill(skills, "external", "name: external\ndescription: external")
        return home, project, root, external_root

    def _unavailable_augment_lock_fault(self, root, case):
        if case == "managed-root-open-error":
            return self.fault_environment(
                f"""
                import errno
                import os
                managed_root = {str(root)!r}
                original_open = os.open
                def fail_managed_root_open(path, *args, **kwargs):
                    if os.fsdecode(os.fspath(path)) == managed_root:
                        raise OSError(
                            errno.EIO, os.strerror(errno.EIO), managed_root
                        )
                    return original_open(path, *args, **kwargs)
                os.open = fail_managed_root_open
                """
            )
        elif case == "lock-open-error":
            return self.fault_environment(
                """
                import errno
                import os
                original_open = os.open
                def fail_advisory_lock_open(name, *args, **kwargs):
                    if (
                        name == ".skillset.lock"
                        and kwargs.get("dir_fd") is not None
                    ):
                        raise OSError(
                            errno.EIO, os.strerror(errno.EIO), name
                        )
                    return original_open(name, *args, **kwargs)
                os.open = fail_advisory_lock_open
                """
            )
        if case == "lock-fstat-error":
            return self._augment_lock_fstat_fault()
        if case == "lock-flock-error":
            return self._augment_lock_flock_fault()
        return None

    def _augment_lock_fstat_fault(self):
        return self.fault_environment(
            """
            import errno
            import os
            lock_descriptor = None
            fstat_failed = False
            original_open = os.open
            original_fstat = os.fstat
            def track_advisory_lock_open(name, *args, **kwargs):
                global lock_descriptor
                descriptor = original_open(name, *args, **kwargs)
                if (
                    name == ".skillset.lock"
                    and kwargs.get("dir_fd") is not None
                ):
                    lock_descriptor = descriptor
                return descriptor
            def fail_advisory_lock_fstat(descriptor, *args, **kwargs):
                global fstat_failed
                if descriptor == lock_descriptor and not fstat_failed:
                    fstat_failed = True
                    raise OSError(
                        errno.EIO, os.strerror(errno.EIO), ".skillset.lock"
                    )
                return original_fstat(descriptor, *args, **kwargs)
            os.open = track_advisory_lock_open
            os.fstat = fail_advisory_lock_fstat
            """
        )

    def _augment_lock_flock_fault(self):
        return self.fault_environment(
            """
            import errno
            import fcntl
            import os
            lock_descriptor = None
            original_open = os.open
            original_flock = fcntl.flock
            def track_advisory_lock_open(name, *args, **kwargs):
                global lock_descriptor
                descriptor = original_open(name, *args, **kwargs)
                if (
                    name == ".skillset.lock"
                    and kwargs.get("dir_fd") is not None
                ):
                    lock_descriptor = descriptor
                return descriptor
            def fail_advisory_lock_flock(descriptor, operation):
                if descriptor == lock_descriptor and operation & fcntl.LOCK_EX:
                    raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
                return original_flock(descriptor, operation)
            os.open = track_advisory_lock_open
            fcntl.flock = fail_advisory_lock_flock
            """
        )

    def test_augment_skills_list_falls_back_from_fifo_lock_without_mutation(self):
        home = self.new_home("augment-discovery-fifo-lock")
        project = self.sandbox / "augment-discovery-fifo-lock-project"
        project.mkdir()
        root = home / ".agents"
        root.mkdir()
        lock_path = root / ".skillset.lock"
        os.mkfifo(lock_path)
        skills = home / ".augment" / "skills"
        skills.mkdir(parents=True)
        self.write_skill(skills, "external", "name: external\ndescription: external")
        before_home = self.filesystem_snapshot(home)
        before_project = self.filesystem_snapshot(project)

        try:
            result = self.run_cli(
                "augment", "skills", "list", home=home, cwd=project, timeout=1
            )
        except subprocess.TimeoutExpired:
            self.fail("Auggie discovery blocked while opening a FIFO advisory lock")

        directory = "~/.augment/skills/external"
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            result.stdout,
            "".join(
                (
                    "SKILL    | SOURCE     | "
                    + "DIRECTORY".ljust(len(directory))
                    + "\n",
                    "---------|------------|" + "-" * (len(directory) + 1) + "\n",
                    f"external | ~/.augment | {directory}\n",
                )
            ),
        )
        self.assertTrue(stat.S_ISFIFO(lock_path.stat().st_mode))
        self.assertEqual(self.filesystem_snapshot(home), before_home)
        self.assertEqual(self.filesystem_snapshot(project), before_project)
