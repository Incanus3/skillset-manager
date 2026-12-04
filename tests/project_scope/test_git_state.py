import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest import mock

from tests.support import SkillsetTestCase

from skillset.errors import OperationalError


class ProjectStateTests(SkillsetTestCase):
    def test_project_state_registration_round_trip_and_schema_refusal(self):
        from skillset import project

        common = self.sandbox / "metadata"
        common.mkdir()
        self.assertIsNone(project.read_names(common))
        project.write_names(common, ("default", "personal"))
        state = common / "project-skillsets.json"
        self.assertEqual(
            json.loads(state.read_text()),
            {"version": 1, "names": ["default", "personal"]},
        )
        self.assertEqual(project.read_names(common), ("default", "personal"))
        for value in (
            {"version": True, "names": ["default"]},
            {"version": 2, "names": ["default"]},
            {"version": 1, "names": []},
            {"version": 1, "names": ["default", "default"]},
            {"version": 1, "names": ["personal", "default"]},
            {"version": 1, "names": ["../default"]},
            {"version": 1, "names": ["default"], "home": "/tmp"},
        ):
            with self.subTest(value=value):
                state.write_text(json.dumps(value))
                before = state.read_bytes()
                with self.assertRaises(OperationalError):
                    project.read_names(common)
                self.assertEqual(state.read_bytes(), before)

    def test_project_state_registration_invalid_data_and_file_shapes(self):
        from skillset import project

        common = self.sandbox / "metadata"
        common.mkdir()
        state = common / "project-skillsets.json"
        for contents in (
            b"[]",
            b"null",
            b"{",
            b"\xff",
            b'{"version": 1, "names": "default"}',
            b'{"version": 1, "names": [3]}',
            b'{"version": "1", "names": ["default"]}',
            b'{"version": 1, "names": ["UPPER"]}',
        ):
            with self.subTest(contents=contents):
                state.write_bytes(contents)
                with self.assertRaisesRegex(OperationalError, str(state)):
                    project.read_names(common)
                self.assertEqual(state.read_bytes(), contents)
        target = common / "elsewhere"
        target.write_text('{"version": 1, "names": ["default"]}')
        state.unlink()
        state.symlink_to(target)
        with self.assertRaisesRegex(OperationalError, "regular file"):
            project.read_names(common)
        self.assertTrue(state.is_symlink())
        state.unlink()
        state.mkdir()
        with self.assertRaisesRegex(OperationalError, "regular file"):
            project.read_names(common)
        self.assertTrue(state.is_dir())

    def test_project_state_registration_replace_failure_cleans_staging(self):
        from skillset import project

        common = self.sandbox / "metadata"
        common.mkdir()
        project.write_names(common, ("default",))
        state = common / "project-skillsets.json"
        before = state.read_bytes()
        with (
            mock.patch(
                "skillset.project.os.replace", side_effect=OSError("disk error")
            ),
            self.assertRaisesRegex(OperationalError, "disk error"),
        ):
            project.write_names(common, ("default", "personal"))
        self.assertEqual(state.read_bytes(), before)
        self.assertEqual(list(common.iterdir()), [state])
        project.write_names(common, ())
        self.assertIsNone(project.read_names(common))
        self.assertEqual(list(common.iterdir()), [])
        project.write_names(common, ())

    def test_project_state_registration_read_error_is_not_absence(self):
        from skillset import project

        common = self.sandbox / "metadata"
        common.mkdir()
        project.write_names(common, ("default",))
        with (
            mock.patch.object(
                Path, "read_text", side_effect=PermissionError("unreadable")
            ),
            self.assertRaisesRegex(OperationalError, "unreadable"),
        ):
            project.read_names(common)

    def test_project_state_git_version_floor_and_suffixes(self):
        from skillset import project

        repo = self.new_repository()
        for version in ("git version 2.53.9\n", "git version unknown\n"):
            with (
                self.subTest(version=version),
                self.git_version(version),
                self.assertRaisesRegex(OperationalError, "Git 2.54 or newer"),
            ):
                project.discover(repo)
        for version in (
            "git version 2.54.0\n",
            "git version 2.54.0.rc1\n",
            "git version 2.54.0.windows.1\n",
            "git version 3.0.0\n",
        ):
            with self.subTest(version=version), self.git_version(version):
                found = project.discover(repo)
                self.assertEqual(found.common_dir, repo / ".git")
                self.assertEqual(found.current_root, repo)
                self.assertEqual(found.worktrees, (repo,))

    def test_project_state_optional_discovery_without_git_or_repository(self):
        from skillset import project

        with self.git_version("git version 2.54.0"):
            self.assertIsNone(project.discover(self.home, required=False))
            with self.assertRaisesRegex(OperationalError, "requires a Git worktree"):
                project.discover(self.home)
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("git")):
            self.assertIsNone(project.discover(self.home, required=False))
            with self.assertRaisesRegex(OperationalError, "Git"):
                project.discover(self.home)
        self.assertFalse(self.root.exists())

    def test_project_state_optional_discovery_skips_inventory_and_version(self):
        from skillset import project

        repo = self.new_repository()
        sibling = self.sandbox / "missing"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        shutil.rmtree(sibling)
        run = subprocess.run

        def discovery_only(command, *args, **kwargs):
            if "--version" in command or "worktree" in command:
                raise AssertionError("overview must not check version or inventory")
            return run(command, *args, **kwargs)

        with (
            mock.patch.dict(os.environ, self.git_environment(), clear=True),
            mock.patch("subprocess.run", side_effect=discovery_only),
        ):
            found = project.discover(repo, required=False)
        self.assertEqual(found.common_dir, repo / ".git")
        self.assertEqual(found.current_root, repo)
        self.assertEqual(found.worktrees, ())

    def test_project_state_subdirectory_detached_locked_and_linked_worktrees(self):
        self.require_native_hooks()
        from skillset import project

        repo = self.new_repository()
        sibling = self.sandbox / "a-linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.git(repo, "worktree", "lock", str(sibling), "--reason", "keep")
        nested = sibling / "nested"
        nested.mkdir()
        self.git(repo, "checkout", "--detach", "-q")
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            found = project.discover(nested)
        self.assertEqual(found.common_dir, repo / ".git")
        self.assertEqual(found.current_root, sibling)
        self.assertEqual(found.worktrees, (sibling, repo))
        self.assertIn(
            "locked keep", self.git(repo, "worktree", "list", "--porcelain").stdout
        )

    def test_project_state_bare_root_refused_and_linked_worktree_supported(self):
        self.require_native_hooks()
        from skillset import project

        repo = self.new_repository()
        bare = self.sandbox / "bare.git"
        self.git(self.sandbox, "clone", "--bare", str(repo), str(bare))
        linked = self.sandbox / "bare-linked"
        self.git(bare, "worktree", "add", "--detach", str(linked))
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            self.assertIsNone(project.discover(bare, required=False))
            with self.assertRaisesRegex(OperationalError, "requires a Git worktree"):
                project.discover(bare)
            found = project.discover(linked)
        self.assertEqual(found.common_dir, bare)
        self.assertEqual(found.current_root, linked)
        self.assertEqual(found.worktrees, (linked,))

    def test_project_state_independent_clone_and_submodule_identity(self):
        self.require_native_hooks()
        from skillset import project

        repo = self.new_repository()
        clone = self.sandbox / "clone"
        self.git(self.sandbox, "clone", str(repo), str(clone))
        self.git(
            repo,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            str(clone),
            "module",
        )
        module = repo / "module"
        linked_module = self.sandbox / "submodule-linked"
        self.git(module, "worktree", "add", "--detach", str(linked_module))
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            original = project.discover(repo)
            independent = project.discover(clone)
            submodule = project.discover(module)
            linked_submodule = project.discover(linked_module)
        self.assertEqual(original.common_dir, repo / ".git")
        self.assertEqual(independent.common_dir, clone / ".git")
        self.assertEqual(independent.worktrees, (clone,))
        self.assertEqual(submodule.common_dir, repo / ".git" / "modules" / "module")
        self.assertEqual(submodule.current_root, module)
        self.assertEqual(submodule.worktrees, (module, linked_module))
        self.assertEqual(
            linked_submodule.common_dir, repo / ".git" / "modules" / "module"
        )
        self.assertEqual(linked_submodule.current_root, linked_module)
        self.assertEqual(linked_submodule.worktrees, (module, linked_module))

    def test_project_state_nul_inventory_preserves_spaces_and_newlines(self):
        self.require_native_hooks()
        from skillset import project

        repo = self.new_repository("repo with space\nand newline")
        sibling = self.sandbox / "a linked\nworktree "
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            found = project.discover(sibling)
        self.assertEqual(found.common_dir, repo / ".git")
        self.assertEqual(found.current_root, sibling)
        self.assertEqual(found.worktrees, (sibling, repo))

    def test_project_state_missing_worktree_is_not_pruned(self):
        self.require_native_hooks()
        from skillset import project

        repo = self.new_repository()
        sibling = self.sandbox / "missing"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        shutil.rmtree(sibling)
        before = self.git(repo, "worktree", "list", "--porcelain", "-z").stdout
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            with self.assertRaisesRegex(
                OperationalError, "cannot inspect registered worktree"
            ) as error:
                project.discover(repo)
            self.assertIn(str(sibling), str(error.exception))
            found = project.discover(repo, inventory=False)
        self.assertEqual(found.worktrees, ())
        self.assertEqual(
            self.git(repo, "worktree", "list", "--porcelain", "-z").stdout, before
        )

    def test_project_state_mismatched_worktree_identity_is_refused(self):
        self.require_native_hooks()
        from skillset import project

        repo = self.new_repository()
        sibling = self.sandbox / "sibling"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        shutil.rmtree(sibling)
        self.new_repository("sibling")
        with (
            mock.patch.dict(os.environ, self.git_environment(), clear=True),
            self.assertRaisesRegex(
                OperationalError, "cannot inspect registered worktree"
            ) as error,
        ):
            project.discover(repo)
        self.assertIn(str(sibling), str(error.exception))
        self.assertIn("common directory", str(error.exception))
        self.assertTrue((sibling / ".git").is_dir())

    def test_project_state_sibling_inspection_clears_only_child_git_environment(self):
        self.require_native_hooks()
        from skillset import project

        repo = self.new_repository()
        sibling = self.sandbox / "sibling"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        extra = {"GIT_DIR": str(repo / ".git"), "GIT_WORK_TREE": str(repo)}
        with mock.patch.dict(os.environ, self.git_environment(extra), clear=True):
            before = os.environ.copy()
            found = project.discover(repo)
            self.assertEqual(os.environ.copy(), before)
        self.assertEqual(found.current_root, repo)
        self.assertEqual(found.common_dir, repo / ".git")
        self.assertEqual(found.worktrees, (repo, sibling))
