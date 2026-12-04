import os
from pathlib import Path
from unittest import mock

from tests.support import SkillsetTestCase

from skillset.errors import OperationalError


class CodexProjectionTests(SkillsetTestCase):
    def test_codex_projection_preserves_then_removes_preexisting_canonical_link(self):
        from skillset import codex

        self.make_managed_layout(self.home)
        worktree = self.sandbox / "checkout"
        (worktree / ".codex" / "skills").mkdir(parents=True)
        link = worktree / ".codex" / "skills" / "default"
        target = str(self.root / "skillsets" / "default" / "skills")
        link.symlink_to(target + "/")
        codex.preflight_at(self.root, ("default",), worktree)
        self.assertEqual(codex.reconcile_at(self.root, ("default",), worktree), ())
        self.assertEqual(os.readlink(link), target + "/")
        self.assertEqual(
            codex.reconcile_at(self.root, ("default",), worktree, removing=True), ()
        )
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(link.parent.is_dir())

    def test_codex_projection_preflight_and_removal_do_not_create_containers(self):
        from skillset import codex

        worktree = self.sandbox / "checkout"
        worktree.mkdir()
        for partial in (False, True):
            with self.subTest(partial=partial):
                if partial:
                    (worktree / ".codex").mkdir()
                before = self.filesystem_snapshot(worktree)
                self.assertIsNone(codex.skills_directory_at(worktree))
                codex.preflight_at(self.root, ("default",), worktree)
                codex.preflight_at(self.root, ("default",), worktree, removing=True)
                self.assertEqual(
                    codex.reconcile_at(
                        self.root, ("default",), worktree, removing=True
                    ),
                    (),
                )
                self.assertEqual(self.filesystem_snapshot(worktree), before)
        self.assertEqual(codex.reconcile_at(self.root, ("default",), worktree), ())
        self.assertEqual(
            os.readlink(worktree / ".codex" / "skills" / "default"),
            str(self.root / "skillsets" / "default" / "skills"),
        )
        self.assertFalse(self.root.exists())

    def test_codex_projection_preserves_unrelated_entries(self):
        from skillset import codex

        target = str(self.root / "skillsets" / "default" / "skills")
        for kind in ("relative", "different", "directory", "file"):
            with self.subTest(kind=kind):
                worktree = self.sandbox / kind
                skills = worktree / ".codex" / "skills"
                skills.mkdir(parents=True)
                link = skills / "default"
                if kind == "relative":
                    link.symlink_to(os.path.relpath(target, skills))
                elif kind == "different":
                    link.symlink_to(self.sandbox / "other")
                elif kind == "directory":
                    link.mkdir()
                else:
                    link.write_text("unrelated")
                before = self.filesystem_snapshot(worktree)
                self.assertFalse(
                    codex.canonical_link_at(self.root, "default", worktree)
                )
                with self.assertRaisesRegex(OperationalError, "entry already exists"):
                    codex.preflight_at(self.root, ("default",), worktree)
                errors = codex.reconcile_at(self.root, ("default",), worktree)
                self.assertEqual(len(errors), 1)
                self.assertIn(str(link), errors[0])
                codex.preflight_at(self.root, ("default",), worktree, removing=True)
                self.assertEqual(
                    codex.reconcile_at(
                        self.root, ("default",), worktree, removing=True
                    ),
                    (),
                )
                self.assertEqual(self.filesystem_snapshot(worktree), before)

    def test_codex_projection_refuses_nonreal_containers(self):
        from skillset import codex

        for level in (".codex", "skills"):
            for kind in ("symlink", "file"):
                with self.subTest(level=level, kind=kind):
                    worktree = self.sandbox / (level + kind)
                    worktree.mkdir()
                    container = worktree / ".codex"
                    if level == "skills":
                        container.mkdir()
                        container /= "skills"
                    if kind == "symlink":
                        target = self.sandbox / (level + "target")
                        target.mkdir(exist_ok=True)
                        container.symlink_to(target)
                    else:
                        container.write_text("unrelated")
                    before = self.filesystem_snapshot(self.sandbox)
                    for removing in (False, True):
                        with self.assertRaisesRegex(OperationalError, "real directory"):
                            codex.preflight_at(
                                self.root, ("default",), worktree, removing=removing
                            )
                        errors = codex.reconcile_at(
                            self.root, ("default",), worktree, removing=removing
                        )
                        self.assertEqual(len(errors), 1)
                        self.assertIn(str(container), errors[0])
                    self.assertEqual(self.filesystem_snapshot(self.sandbox), before)

    def test_codex_projection_removes_normalized_dangling_link_only_at_root(self):
        from skillset import codex

        worktree = self.sandbox / "checkout"
        nested = worktree / "nested"
        target = str(self.root / "skillsets" / "default" / "skills")
        for directory in (worktree, nested):
            skills = directory / ".codex" / "skills"
            skills.mkdir(parents=True)
            (skills / "default").symlink_to(target + "/../skills//")
        self.assertFalse(self.root.exists())
        self.assertTrue(codex.canonical_link_at(self.root, "default", worktree))
        codex.preflight_at(self.root, ("default",), worktree, removing=True)
        self.assertEqual(
            codex.reconcile_at(self.root, ("default",), worktree, removing=True), ()
        )
        self.assertFalse(os.path.lexists(worktree / ".codex" / "skills" / "default"))
        self.assertEqual(
            os.readlink(nested / ".codex" / "skills" / "default"),
            target + "/../skills//",
        )
        self.assertTrue((worktree / ".codex" / "skills").is_dir())

    def test_codex_projection_continues_after_ordinary_link_errors(self):
        from skillset import codex

        worktree = self.sandbox / "checkout"
        skills = worktree / ".codex" / "skills"
        skills.mkdir(parents=True)
        failed = skills / "default"
        successful = skills / "personal"
        symlink = os.symlink

        def create(target, link):
            if link == failed:
                raise OSError("disk error")
            return symlink(target, link)

        with mock.patch("skillset.codex.os.symlink", side_effect=create):
            errors = codex.reconcile_at(self.root, ("default", "personal"), worktree)
        self.assertEqual(len(errors), 1)
        self.assertIn(str(failed), errors[0])
        self.assertIn("disk error", errors[0])
        self.assertFalse(os.path.lexists(failed))
        self.assertEqual(
            os.readlink(successful),
            str(self.root / "skillsets" / "personal" / "skills"),
        )
        failed.symlink_to(self.root / "skillsets" / "default" / "skills")
        unlink = Path.unlink

        def remove(link, *args, **kwargs):
            if link == failed:
                raise OSError("disk error")
            return unlink(link, *args, **kwargs)

        with mock.patch("pathlib.Path.unlink", new=remove):
            errors = codex.reconcile_at(
                self.root, ("default", "personal"), worktree, removing=True
            )
        self.assertEqual(len(errors), 1)
        self.assertIn(str(failed), errors[0])
        self.assertIn("disk error", errors[0])
        self.assertTrue(failed.is_symlink())
        self.assertFalse(os.path.lexists(successful))

    def test_codex_enable_disable_and_list_manage_only_canonical_links(self):
        self.initialize()
        self.make_set(self.root, "personal")
        codex_skills = self.home / ".codex" / "skills"
        codex_skills.mkdir(parents=True)
        (codex_skills / "unmanaged").mkdir()

        enabled = self.run_cli("codex", "enable", "personal")
        listed = self.run_cli_in_process("codex", "list")
        verbose = self.run_cli_in_process("codex", "list", "--verbose")

        link = codex_skills / "personal"
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertTrue(link.is_symlink())
        self.assertEqual(
            os.readlink(link), str(self.root / "skillsets" / "personal" / "skills")
        )
        self.assertEqual(listed.stdout, "[g] personal\n")
        self.assertEqual(
            verbose.stdout,
            "  SKILLSET     | SKILLS\n"
            "  -------------|------------\n"
            "  [g] personal | (no skills)\n",
        )

        enabled_active = self.run_cli_in_process("codex", "enable", "default")
        listed_active = self.run_cli_in_process("codex", "list")
        disabled = self.run_cli_in_process("codex", "disable", "personal")
        after_disable = self.run_cli_in_process("codex", "list")

        self.assertEqual(enabled_active.returncode, 0, enabled_active.stderr)
        self.assertEqual(listed_active.stdout, "[g] default\n[g] personal\n")
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue((codex_skills / "unmanaged").is_dir())
        self.assertEqual(after_disable.stdout, "[g] default\n")

    def test_codex_operations_refuse_noncanonical_links_without_mutation(self):
        self.initialize()
        codex_skills = self.home / ".codex" / "skills"
        codex_skills.mkdir(parents=True)
        link = codex_skills / "default"
        link.symlink_to("/tmp/unmanaged-skills")
        before = self.filesystem_snapshot(self.home)

        for arguments in (
            ("codex", "enable", "default"),
            ("codex", "disable", "default"),
        ):
            with self.subTest(arguments=arguments):
                result = self.run_cli_in_process(*arguments)
                self.assert_refused(result)
                self.assertEqual(self.filesystem_snapshot(self.home), before)

        listed = self.run_cli_in_process("codex", "list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout, "")

    def test_codex_list_and_disable_accept_an_absolute_link_with_trailing_slash(self):
        self.initialize()
        codex_skills = self.home / ".codex" / "skills"
        codex_skills.mkdir(parents=True)
        link = codex_skills / "default"
        link.symlink_to(str(self.root / "skillsets" / "default" / "skills") + "/")

        listed = self.run_cli_in_process("codex", "list")
        disabled = self.run_cli_in_process("codex", "disable", "default")

        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout, "[g] default\n")
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertFalse(os.path.lexists(link))

    def test_codex_local_scope_is_independent_and_visibly_labeled(self):
        self.initialize()
        self.make_set(self.root, "personal")
        project = self.sandbox / "project"
        project.mkdir()

        global_enabled = self.run_cli_in_process("codex", "enable", "default")
        local_enabled = self.run_cli_in_process(
            "codex", "enable", "-l", "personal", cwd=project
        )
        global_list = self.run_cli_in_process("codex", "list", "-g")
        local_list = self.run_cli_in_process("codex", "list", "-l", cwd=project)
        combined_list = self.run_cli_in_process("codex", "list", cwd=project)
        local_verbose = self.run_cli_in_process(
            "codex", "list", "--local", "--verbose", cwd=project
        )

        self.assertEqual(global_enabled.returncode, 0, global_enabled.stderr)
        self.assertEqual(local_enabled.returncode, 0, local_enabled.stderr)
        self.assertTrue((self.home / ".codex" / "skills" / "default").is_symlink())
        self.assertTrue((project / ".codex" / "skills" / "personal").is_symlink())
        self.assertEqual(global_list.stdout, "default\n")
        self.assertEqual(local_list.stdout, "personal\n")
        self.assertEqual(combined_list.stdout, "[g] default\n[l] personal\n")
        self.assertEqual(
            local_verbose.stdout,
            "  SKILLSET | SKILLS\n  ---------|------------\n  personal | (no skills)\n",
        )
        local_disabled = self.run_cli_in_process(
            "codex", "disable", "personal", "-l", cwd=project
        )
        self.assertEqual(local_disabled.returncode, 0, local_disabled.stderr)
        self.assertFalse(os.path.lexists(project / ".codex" / "skills" / "personal"))
        self.assertTrue((self.home / ".codex" / "skills" / "default").is_symlink())

    def test_codex_combined_list_colorizes_scope_labels_only(self):
        self.initialize()
        self.make_set(self.root, "personal")
        project = self.sandbox / "project-colored"
        project.mkdir()
        self.assertEqual(
            self.run_cli_in_process("codex", "enable", "default").returncode, 0
        )
        self.assertEqual(
            self.run_cli_in_process(
                "codex", "enable", "personal", "-l", cwd=project
            ).returncode,
            0,
        )

        combined = self.run_cli_tty("codex", "list", cwd=project)
        global_only = self.run_cli_tty("codex", "list", "-g", cwd=project)

        self.assertEqual(combined.returncode, 0, combined.stderr)
        self.assertIn("\x1b[36m[g]\x1b[0m default", combined.stdout)
        self.assertIn("\x1b[32m[l]\x1b[0m personal", combined.stdout)
        self.assertEqual(global_only.returncode, 0, global_only.stderr)
        self.assertNotIn("[g]", global_only.stdout)

    def test_codex_enabled_skillsets_must_be_disabled_before_rename_or_remove(self):
        self.initialize()
        self.make_set(self.root, "personal")
        self.assertEqual(
            self.run_cli_in_process("codex", "enable", "personal").returncode, 0
        )
        before = self.filesystem_snapshot(self.home)

        renamed = self.run_cli_in_process("rename", "personal", "renamed")
        removed = self.run_cli_in_process("remove", "personal", "--yes")

        self.assert_refused(renamed)
        self.assert_refused(removed)
        self.assertEqual(self.filesystem_snapshot(self.home), before)
