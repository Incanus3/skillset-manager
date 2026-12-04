import os
import re
from unittest import mock

from tests.support import SkillsetTestCase


class CodexProjectInspectionTests(SkillsetTestCase):
    def test_codex_project_inspection_combined_listing_orders_global_project_local_and_keeps_registration(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        self.assertEqual(
            self.run_cli_in_process("codex", "enable", "default").returncode, 0
        )
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
        listed = self.run_cli_in_process(
            "codex", "list", cwd=repo, extra_environment=self.git_environment()
        )
        self.assertEqual(listed.stdout, "[g] default\n[p] default\n")
        local = self.run_cli_in_process("codex", "list", "--local", cwd=repo)
        self.assertEqual(local.stdout, "default\n")
        self.assertEqual(
            self.run_cli_in_process(
                "codex",
                "disable",
                "default",
                "--local",
                cwd=repo,
                extra_environment=self.git_environment(),
            ).returncode,
            0,
        )
        overview = self.run_cli_in_process(
            "codex", "list", cwd=repo, extra_environment=self.git_environment()
        )
        self.assertEqual(overview.stdout, "[g] default\n[p-] default\n")
        self.assertEqual(overview.returncode, 0, overview.stderr)
        checked = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(checked.stdout, "default\n")
        self.assertEqual(checked.returncode, 1)
        self.assertIn("project link is missing", checked.stderr)

    def test_codex_project_overview_reports_worktree_presence_without_duplicate_local_rows(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
        self.assertEqual(
            self.run_cli_in_process(
                "codex", "enable", "personal", "--local", cwd=sibling
            ).returncode,
            0,
        )
        self.assertEqual(
            self.run_cli_in_process(
                "codex", "disable", "default", "--local", cwd=sibling
            ).returncode,
            0,
        )
        subdir = sibling / "src"
        subdir.mkdir()
        before = (
            self.filesystem_snapshot(self.home),
            self.filesystem_snapshot(repo),
            self.filesystem_snapshot(sibling),
        )
        for cwd, expected in (
            (repo, "[p] default\n"),
            (sibling, "[p-] default\n[l] personal\n"),
            (subdir, "[p-] default\n"),
        ):
            for verbose in (False, True):
                result = self.run_cli_in_process(
                    "codex",
                    "list",
                    *(["-v"] if verbose else []),
                    cwd=cwd,
                    extra_environment=self.git_environment(),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                if verbose:
                    for row in expected.splitlines():
                        self.assertIn(row, result.stdout)
                    self.assertNotIn("[l] default", result.stdout)
                    self.assertEqual(result.stdout.count("default"), 1)
                else:
                    self.assertEqual(result.stdout, expected)
        self.assertEqual(
            (
                self.filesystem_snapshot(self.home),
                self.filesystem_snapshot(repo),
                self.filesystem_snapshot(sibling),
            ),
            before,
        )
        self.assertEqual(
            self.project_operation("disable", "default", repo).returncode, 0
        )
        result = self.run_cli_in_process(
            "codex", "list", cwd=repo, extra_environment=self.git_environment()
        )
        self.assertEqual(result.stdout, "")

    def test_codex_project_inspection_overview_subdirectory_clones_and_no_git_scopes(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.assertEqual(
            self.run_cli_in_process("codex", "enable", "default").returncode, 0
        )
        self.assertEqual(
            self.run_cli_in_process("codex", "disable", "default").returncode, 0
        )
        repo = self.new_repository()
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
        subdir = repo / "src"
        subdir.mkdir()
        self.assertEqual(
            self.run_cli_in_process(
                "codex", "list", cwd=subdir, extra_environment=self.git_environment()
            ).stdout,
            "[p] default\n",
        )
        clone = self.sandbox / "independent"
        self.git(repo, "clone", "-q", str(repo), str(clone))
        self.assertEqual(
            self.run_cli_in_process(
                "codex", "list", cwd=clone, extra_environment=self.git_environment()
            ).stdout,
            "",
        )
        with mock.patch(
            "skillset.project.discover",
            side_effect=AssertionError("explicit scope must not discover Git"),
        ):
            for scope in ("--global", "--local"):
                result = self.run_cli_in_process(
                    "codex",
                    "list",
                    scope,
                    cwd=repo,
                    extra_environment=self.git_environment(),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
        for cwd in (self.home, repo, repo / ".git"):
            result = self.run_cli_in_process(
                "codex",
                "list",
                cwd=cwd,
                extra_environment=self.git_environment({"PATH": "/missing-git"}),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("[p]", result.stdout)
        self.assertEqual(
            self.run_cli_in_process(
                "codex",
                "list",
                cwd=repo / ".git",
                extra_environment=self.git_environment(),
            ).returncode,
            0,
        )

    def test_codex_project_inspection_scope_usage_and_tty_rendering(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository()
        self.assertEqual(
            self.run_cli_in_process("codex", "enable", "default").returncode, 0
        )
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
        self.assertEqual(
            self.run_cli_in_process(
                "codex", "enable", "personal", "--local", cwd=repo
            ).returncode,
            0,
        )
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        for scope in ("--global", "--local", "-g", "-l"):
            result = self.run_cli_in_process(
                "codex",
                "list",
                "--project",
                scope,
                cwd=repo,
                extra_environment=self.git_environment(),
            )
            self.assertEqual(result.returncode, 2)
        self.assertEqual(
            (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)),
            before,
        )
        help_result = self.run_cli_in_process("codex", "list", "--help")
        self.assertIn("--project", help_result.stdout)
        tty_environment = self.git_environment()
        tty_environment.pop("NO_COLOR", None)
        tty_environment["TERM"] = "xterm-256color"
        for marker in ("[p]", "[p-]"):
            if marker == "[p-]":
                self.assertEqual(
                    self.run_cli_in_process(
                        "codex", "disable", "default", "--local", cwd=repo
                    ).returncode,
                    0,
                )
            for verbose in (False, True):
                result = self.run_cli_tty(
                    "codex",
                    "list",
                    *(["-v"] if verbose else []),
                    cwd=repo,
                    terminal_columns=23,
                    extra_environment=tty_environment,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("\x1b[36m[g]\x1b[0m", result.stdout)
                self.assertIn("\x1b[32m[l]\x1b[0m personal", result.stdout)
                self.assertIn(f"\x1b[38;5;208m{marker}\x1b[0m default", result.stdout)
                self.assertNotIn("*", result.stdout)
                if verbose:
                    lines = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout).splitlines()
                    self.assertLessEqual(len(lines[1]), 23)

    def test_codex_project_inspection_discovery_preserves_relative_git_environment(
        self,
    ):
        self.require_native_hooks()
        from skillset.project import discover

        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        subdir = repo / "src"
        subdir.mkdir()
        environment = self.git_environment(
            {"GIT_DIR": "../.git", "GIT_WORK_TREE": ".."}
        )
        with mock.patch.dict(os.environ, environment, clear=True):
            context = discover(subdir)
        self.assertEqual(context.current_root, repo)
        self.assertEqual(context.worktrees, tuple(sorted((repo, sibling))))

    def test_codex_project_inspection_relative_git_environment_reads_healthy_and_disabled_hooks(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
        subdir = repo / "src"
        subdir.mkdir()
        environment = self.git_environment(
            {"GIT_DIR": "../.git", "GIT_WORK_TREE": ".."}
        )
        before = (
            self.filesystem_snapshot(self.home),
            self.filesystem_snapshot(repo),
            self.filesystem_snapshot(sibling),
        )
        normal = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            cwd=subdir,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(
            (normal.returncode, normal.stdout, normal.stderr), (0, "default\n", "")
        )
        healthy = self.run_cli_in_process(
            "codex", "list", "--project", cwd=subdir, extra_environment=environment
        )
        self.assertEqual(
            (healthy.returncode, healthy.stdout, healthy.stderr), (0, "default\n", "")
        )
        self.assertEqual(
            (
                self.filesystem_snapshot(self.home),
                self.filesystem_snapshot(repo),
                self.filesystem_snapshot(sibling),
            ),
            before,
        )
        disabled_environment = dict(
            environment,
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="hook.skillset-project.enabled",
            GIT_CONFIG_VALUE_0="false",
        )
        disabled = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            cwd=subdir,
            extra_environment=disabled_environment,
        )
        self.assertEqual(disabled.returncode, 1)
        self.assertEqual(disabled.stdout, "default\n")
        self.assertIn("project hook is disabled", disabled.stderr)
        self.assertNotIn(str(sibling), disabled.stderr)
        self.assertEqual(
            (
                self.filesystem_snapshot(self.home),
                self.filesystem_snapshot(repo),
                self.filesystem_snapshot(sibling),
            ),
            before,
        )
