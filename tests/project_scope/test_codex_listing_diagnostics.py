import shutil
from pathlib import Path
from unittest import mock

from tests.support import SkillsetTestCase

from skillset.errors import OperationalError


class CodexProjectListingDiagnosticsTests(SkillsetTestCase):
    def test_codex_project_inspection_invalid_sources_remain_visible_and_removable(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        for name in ("missing-metadata", "missing-source", "missing-skills", "manual"):
            if name == "manual":
                self.make_manual_set(self.root, name)
            else:
                self.make_set(self.root, name)
        repo = self.new_repository()
        for name in ("manual", "missing-source", "missing-skills", "missing-metadata"):
            self.assertEqual(self.project_operation("enable", name, repo).returncode, 0)
        (self.root / "skillsets/missing-metadata/.skill-lock.json").unlink()
        shutil.rmtree(self.root / "skillsets/missing-source")
        shutil.rmtree(self.root / "skillsets/missing-skills/skills")
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        for verbose in (False, True):
            with self.subTest(verbose=verbose):
                result = self.run_cli_in_process(
                    "codex",
                    "list",
                    "--project",
                    *(["-v"] if verbose else []),
                    cwd=repo,
                    extra_environment=self.git_environment(),
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("manual [m]", result.stdout)
                self.assertNotIn("*", result.stdout)
                for name in ("missing-metadata", "missing-source", "missing-skills"):
                    self.assertIn(name, result.stdout)
                    self.assertIn(name, result.stderr)
                self.assertEqual(result.stdout.count("[invalid:"), 3)
                if verbose:
                    self.assertNotIn("|  [invalid:", result.stdout)
                self.assertLess(
                    result.stdout.index("manual"),
                    result.stdout.index("missing-metadata"),
                )
                self.assertNotIn("project link is missing", result.stderr)
        self.assertEqual(
            (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)),
            before,
        )
        for name in ("missing-source", "missing-metadata", "missing-skills", "manual"):
            result = self.project_operation("disable", name, repo)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_codex_project_inspection_checks_every_projection_and_hook_read_only(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        siblings = []
        for name in ("missing", "collision", "unavailable"):
            sibling = self.sandbox / name
            self.git(repo, "worktree", "add", "--detach", str(sibling))
            siblings.append(sibling)
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
        (siblings[0] / ".codex/skills/default").unlink()
        collision = siblings[1] / ".codex/skills/default"
        collision.unlink()
        collision.mkdir()
        shutil.rmtree(siblings[2])
        self.git(
            repo, "config", "--local", "--unset-all", "hook.skillset-project.event"
        )
        before = (
            self.filesystem_snapshot(self.home),
            self.filesystem_snapshot(repo),
            self.filesystem_snapshot(siblings[0]),
            self.filesystem_snapshot(siblings[1]),
        )
        result = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(result.stdout, "default\n")
        self.assertEqual(result.returncode, 1)
        for message in (
            "project link is missing",
            "Codex skillset entry already exists",
            "cannot inspect registered worktree",
            "project hook is incomplete",
        ):
            self.assertIn(message, result.stderr)
        self.assertEqual(
            (
                self.filesystem_snapshot(self.home),
                self.filesystem_snapshot(repo),
                self.filesystem_snapshot(siblings[0]),
                self.filesystem_snapshot(siblings[1]),
            ),
            before,
        )

    def test_codex_project_inspection_unregistered_clone_ignores_stale_worktree(self):
        self.require_native_hooks()
        repo = self.new_repository()
        sibling = self.sandbox / "missing"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        shutil.rmtree(sibling)
        before = self.filesystem_snapshot(repo)
        for options in ((), ("--verbose",)):
            result = self.run_cli_in_process(
                "codex",
                "list",
                "--project",
                *options,
                cwd=repo,
                extra_environment=self.git_environment(),
            )
            self.assertEqual(
                (result.returncode, result.stdout, result.stderr), (0, "", "")
            )
        self.assertEqual(self.filesystem_snapshot(repo), before)
        self.assertFalse(self.root.exists())
        self.git(
            repo,
            "config",
            "--local",
            "hook.skillset-project.command",
            "operator command",
        )
        orphan = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(orphan.returncode, 1)
        self.assertIn("project hook configuration conflicts", orphan.stderr)
        self.assertNotIn("cannot inspect registered worktree", orphan.stderr)

    def test_codex_project_inspection_empty_orphan_and_malformed_state(self):
        self.require_native_hooks()
        repo = self.new_repository()
        before = self.filesystem_snapshot(repo)
        for options in ((), ("--verbose",)):
            empty = self.run_cli_in_process(
                "codex",
                "list",
                "--project",
                *options,
                cwd=repo,
                extra_environment=self.git_environment(),
            )
            self.assertEqual(
                (empty.returncode, empty.stdout, empty.stderr), (0, "", "")
            )
        self.assertFalse(self.root.exists())
        self.assertEqual(self.filesystem_snapshot(repo), before)
        self.git(
            repo,
            "config",
            "--local",
            "hook.skillset-project.command",
            "operator command",
        )
        orphan = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(orphan.returncode, 1)
        self.assertIn("project hook configuration conflicts", orphan.stderr)
        self.make_managed_layout(self.home)
        self.assertEqual(
            self.run_cli_in_process("codex", "enable", "default").returncode, 0
        )
        registry = repo / ".git/project-skillsets.json"
        registry.write_text("broken json")
        local = self.run_cli_in_process(
            "codex",
            "enable",
            "default",
            "--local",
            cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(local.returncode, 0)
        before = self.filesystem_snapshot(repo)
        for options in ((), ("--project",)):
            result = self.run_cli_in_process(
                "codex",
                "list",
                *options,
                cwd=repo,
                extra_environment=self.git_environment(),
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("invalid project registration", result.stderr)
            self.assertEqual(
                result.stdout, "" if options else "[g] default\n[l] default\n"
            )
        self.assertEqual(self.filesystem_snapshot(repo), before)

    def test_codex_project_inspection_hook_disabled_conflicts_and_inventory_annotations(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        self.write_skill(self.root / "skillsets/default/skills", "alpha", "name: alpha")
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
        healthy = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            "-v",
            cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(healthy.returncode, 0, healthy.stderr)
        self.assertIn("[invalid: missing description]", healthy.stdout)
        self.git(repo, "config", "--local", "hook.skillset-project.enabled", "false")
        disabled = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(disabled.returncode, 1)
        self.assertIn("project hook is disabled", disabled.stderr)
        overview = self.run_cli_in_process(
            "codex", "list", cwd=repo, extra_environment=self.git_environment()
        )
        self.assertEqual(overview.returncode, 0, overview.stderr)
        self.assertEqual(overview.stdout, "[p] default\n")
        self.git(
            repo,
            "config",
            "--local",
            "hook.skillset-project.command",
            "external command",
        )
        conflict = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(conflict.returncode, 1)
        self.assertIn("project hook configuration conflicts", conflict.stderr)

    def test_codex_project_inspection_overview_keeps_present_invalid_registered_sources(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository()
        self.assertEqual(
            self.run_cli_in_process("codex", "enable", "default").returncode, 0
        )
        for name in ("default", "personal"):
            self.assertEqual(self.project_operation("enable", name, repo).returncode, 0)
        source = self.root / "skillsets/personal"
        for invalid in ("missing-lock", "invalid-lock", "missing-skills"):
            with self.subTest(invalid=invalid):
                if invalid == "missing-lock":
                    (source / ".skill-lock.json").unlink()
                elif invalid == "invalid-lock":
                    (source / ".skill-lock.json").write_text("not JSON")
                else:
                    shutil.rmtree(source / "skills")
                before = (
                    self.filesystem_snapshot(self.home),
                    self.filesystem_snapshot(repo),
                )
                self._assert_codex_overview_with_invalid_project_source(repo, source)
                self.assertEqual(
                    (
                        self.filesystem_snapshot(self.home),
                        self.filesystem_snapshot(repo),
                    ),
                    before,
                )
                shutil.rmtree(source)
                self.make_set(self.root, "personal")
        for name in ("personal", "default"):
            self.assertEqual(
                self.project_operation("disable", name, repo).returncode, 0
            )
        (source / ".skill-lock.json").unlink()
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        for verbose in (False, True):
            refused = self.run_cli_in_process(
                "codex",
                "list",
                *(["-v"] if verbose else []),
                cwd=repo,
                extra_environment=self.git_environment(),
            )
            self.assertEqual(refused.returncode, 1, refused.stderr)
            self.assertEqual(refused.stdout, "")
            self.assertIn(str(source), refused.stderr)
        self.assertEqual(
            (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)),
            before,
        )

    def _assert_codex_overview_with_invalid_project_source(self, repo, source):
        for verbose in (False, True):
            result = self.run_cli_in_process(
                "codex",
                "list",
                *(["-v"] if verbose else []),
                cwd=repo,
                extra_environment=self.git_environment(),
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("[p] default", result.stdout)
            self.assertIn("[p] personal", result.stdout)
            self.assertEqual(result.stdout.count("[invalid:"), 1)
            self.assertLess(
                result.stdout.index("[p] default"), result.stdout.index("[p] personal")
            )
            self.assertNotIn("[g]", result.stdout)
            self.assertNotIn("[l]", result.stdout)
            self.assertIn(str(source), result.stderr)
            if verbose:
                self.assertIn("SKILLS", result.stdout)
        for scope in ("--global", "--local"):
            refused = self.run_cli_in_process(
                "codex",
                "list",
                scope,
                cwd=repo,
                extra_environment=self.git_environment(),
            )
            self.assertEqual(refused.returncode, 1, refused.stderr)
            self.assertEqual(refused.stdout, "")

    def test_codex_project_inspection_removed_inactive_source_overview_and_unavailable_root(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "a-removed")
        repo = self.new_repository()
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
        self.assertEqual(
            self.project_operation("enable", "a-removed", repo).returncode, 0
        )
        self.assertFalse((self.root / ".skillset.lock").exists())
        shutil.rmtree(self.root / "skillsets/a-removed")
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        for verbose in (False, True):
            result = self.run_cli_in_process(
                "codex",
                "list",
                *(["-v"] if verbose else []),
                cwd=repo,
                extra_environment=self.git_environment(),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("[p] a-removed", result.stdout)
            self.assertIn("[invalid:", result.stdout)
            self.assertLess(
                result.stdout.index("[p] a-removed"), result.stdout.index("[p] default")
            )
        self.assertEqual(
            (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)),
            before,
        )
        shutil.rmtree(self.root)
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        result = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("a-removed [invalid:", result.stdout)
        self.assertIn("default [invalid:", result.stdout)
        self.assertNotIn("project link is missing", result.stderr)
        self.assertEqual(
            (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)),
            before,
        )
        self.assertEqual(
            self.project_operation("disable", "a-removed", repo).returncode, 0
        )
        self.assertEqual(
            self.project_operation("disable", "default", repo).returncode, 0
        )
        self.assertFalse(self.root.exists())

    def test_codex_project_inspection_unreadable_registration_and_safe_paths(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository("repo with\nnewline")
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
        registry = repo / ".git/project-skillsets.json"
        read_text = Path.read_text

        def refuse_registration(path, *args, **kwargs):
            if path == registry:
                raise PermissionError("registration is unreadable")
            return read_text(path, *args, **kwargs)

        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        with mock.patch.object(Path, "read_text", refuse_registration):
            for options in ((), ("--project",)):
                result = self.run_cli_in_process(
                    "codex",
                    "list",
                    *options,
                    cwd=repo,
                    extra_environment=self.git_environment(),
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("invalid project registration", result.stderr)
                self.assertIn("registration is unreadable", result.stderr)
                self.assertIn("repo with\\x0anewline", result.stderr)
                self.assertEqual(result.stdout, "" if options else "[l] default\n")
        self.assertEqual(
            (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)),
            before,
        )
        (repo / ".codex/skills/default").unlink()
        before = (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo))
        result = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("repo with\\x0anewline", result.stderr)
        self.assertNotIn("repo with\nnewline", result.stderr)
        self.assertEqual(
            (self.filesystem_snapshot(self.home), self.filesystem_snapshot(repo)),
            before,
        )

    def test_codex_project_inspection_hook_read_failure_keeps_rows_and_other_diagnostics(
        self,
    ):
        self.require_native_hooks()
        from skillset import project

        self.make_managed_layout(self.home)
        repo = self.new_repository()
        sibling = self.sandbox / "linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
        for worktree in (repo, sibling):
            (worktree / ".codex/skills/default").unlink()
        original_git = project._git
        for invalid_source in (False, True):
            if invalid_source:
                (self.root / "skillsets/default/.skill-lock.json").unlink()
            for hook_only in (False, True):
                with self.subTest(invalid_source=invalid_source, hook_only=hook_only):
                    environment_reads = 0

                    def fail_health_read(
                        cwd, *arguments, hook_only=hook_only, **kwargs
                    ):
                        nonlocal environment_reads
                        if arguments == ("rev-parse", "--local-env-vars"):
                            environment_reads += 1
                            if not hook_only or environment_reads == 2:
                                raise OperationalError("ordinary Git read failed")
                        return original_git(cwd, *arguments, **kwargs)

                    before = (
                        self.filesystem_snapshot(self.home),
                        self.filesystem_snapshot(repo),
                        self.filesystem_snapshot(sibling),
                    )
                    with mock.patch.object(project, "_git", fail_health_read):
                        result = self.run_cli_in_process(
                            "codex",
                            "list",
                            "--project",
                            cwd=repo,
                            extra_environment=self.git_environment(),
                        )
                    self._assert_codex_listing_with_hook_read_failure(
                        result, invalid_source, hook_only, sibling
                    )
                    self.assertEqual(
                        (
                            self.filesystem_snapshot(self.home),
                            self.filesystem_snapshot(repo),
                            self.filesystem_snapshot(sibling),
                        ),
                        before,
                    )

    def _assert_codex_listing_with_hook_read_failure(
        self, result, invalid_source, hook_only, sibling
    ):
        self.assertEqual(result.returncode, 1)
        if invalid_source:
            self.assertIn("default [invalid:", result.stdout)
            self.assertIn("invalid project source", result.stderr)
        else:
            self.assertEqual(result.stdout, "default\n")
        self.assertIn("ordinary Git read failed", result.stderr)
        self.assertIn("cannot inspect project hook", result.stderr)
        self.assertIn("project link is missing", result.stderr)
        if hook_only:
            self.assertIn(str(sibling / ".codex/skills/default"), result.stderr)
