import os
import re
from pathlib import Path
from unittest import mock

from tests.support import SkillsetTestCase


class ProjectHookConfigurationTests(SkillsetTestCase):
    def test_project_hook_config_owned_recovery_and_remove_preserve_unrelated_settings(
        self,
    ):
        from skillset import project

        self.require_native_hooks()
        repository = self.new_repository()
        self.git(repository, "config", "--local", "core.hooksPath", "custom hooks")
        self.git(repository, "config", "--local", "hook.other.command", "true")
        self.git(repository, "config", "--local", "hook.other.event", "post-checkout")
        with self.git_version("git version 2.54.0"):
            context = project.discover(repository)
            self.assertEqual(
                project.hook_config_errors(context, registered=False, enabling=True), ()
            )
            self.assertEqual(
                project.hook_config_errors(context, registered=True, enabling=True), ()
            )
            self.assertFalse(project.hook_is_complete(context))
            for absent in ("command", "event", None):
                project.install_hook(context)
                if absent:
                    self.git(
                        repository,
                        "config",
                        "--local",
                        "--unset-all",
                        "hook.skillset-project." + absent,
                    )
                before = (context.common_dir / "config").read_bytes()
                self.assertEqual(
                    project.hook_config_errors(context, registered=True, enabling=True),
                    (),
                )
                self.assertEqual(project.hook_is_complete(context), absent is None)
                self.assertTrue(
                    project.hook_config_errors(context, registered=False, enabling=True)
                )
                self.assertEqual((context.common_dir / "config").read_bytes(), before)
            project.remove_hook(context)
            project.remove_hook(context)
        self.assertEqual(
            self.git(repository, "config", "--get", "core.hooksPath").stdout,
            "custom hooks\n",
        )
        self.assertEqual(
            self.git(repository, "config", "--get", "hook.other.command").stdout,
            "true\n",
        )
        self.assertEqual(
            self.git(repository, "config", "--get", "hook.other.event").stdout,
            "post-checkout\n",
        )

    def test_project_hook_config_conflict_matrix_preserves_exact_bytes(self):
        from skillset import project

        self.require_native_hooks()
        cases = (
            ("duplicate-command", "command", "owned", True),
            ("duplicate-event", "event", "post-checkout", True),
            ("extra-key", "unknown", "value", False),
            ("changed-command", "command", "true", False),
            ("changed-event", "event", "pre-commit", False),
        )
        for label, key, value, append in cases:
            with self.subTest(label=label), self.git_version("git version 2.54.0"):
                repository = self.new_repository(label)
                context = project.discover(repository)
                project.install_hook(context)
                if value == "owned":
                    value = self.git(
                        repository, "config", "--get", "hook.skillset-project.command"
                    ).stdout.rstrip("\n")
                args = ("--add",) if append else ()
                self.git(
                    repository,
                    "config",
                    "--local",
                    *args,
                    "hook.skillset-project." + key,
                    value,
                )
                before = (context.common_dir / "config").read_bytes()
                for enabling in (False, True):
                    errors = project.hook_config_errors(
                        context, registered=True, enabling=enabling
                    )
                    self.assertTrue(errors)
                    self.assertIn("hook.skillset-project." + key, "\n".join(errors))
                self.assertEqual((context.common_dir / "config").read_bytes(), before)

    def test_project_hook_config_inherited_and_included_owned_keys_conflict(self):
        from skillset import project

        self.require_native_hooks()
        repository = self.new_repository()
        inherited = self.sandbox / "inherited config"
        self.git(
            repository,
            "config",
            "--file",
            str(inherited),
            "hook.skillset-project.command",
            project.HOOK_COMMAND,
        )
        self.git(
            repository,
            "config",
            "--file",
            str(inherited),
            "hook.skillset-project.event",
            "post-checkout",
        )
        inherited_before = inherited.read_bytes()
        with self.git_version(
            "git version 2.54.0", {"GIT_CONFIG_GLOBAL": str(inherited)}
        ):
            context = project.discover(repository)
            before = (context.common_dir / "config").read_bytes()
            self.assertTrue(
                project.hook_config_errors(context, registered=True, enabling=True)
            )
            self.assertEqual((context.common_dir / "config").read_bytes(), before)
            self.assertEqual(inherited.read_bytes(), inherited_before)
        self.git(repository, "config", "--local", "include.path", str(inherited))
        with self.git_version("git version 2.54.0"):
            self.assertTrue(
                project.hook_config_errors(context, registered=True, enabling=False)
            )

    def test_project_hook_config_checks_other_worktree_scope_and_disabled_controls(
        self,
    ):
        from skillset import project

        self.require_native_hooks()
        repository = self.new_repository()
        sibling = self.sandbox / "sibling"
        self.git(repository, "worktree", "add", "-qb", "sibling", str(sibling))
        self.git(repository, "config", "--local", "extensions.worktreeConfig", "true")
        with self.git_version("git version 2.54.0"):
            context = project.discover(repository)
            project.install_hook(context)
            self.git(
                sibling,
                "config",
                "--worktree",
                "hook.skillset-project.event",
                "post-checkout",
            )
            config = Path(
                self.git(
                    sibling, "rev-parse", "--git-path", "config.worktree"
                ).stdout.strip()
            )
            before = config.read_bytes()
            self.assertTrue(
                project.hook_config_errors(context, registered=True, enabling=False)
            )
            self.assertEqual(config.read_bytes(), before)
            self.git(
                sibling,
                "config",
                "--worktree",
                "--unset-all",
                "hook.skillset-project.event",
            )
            self.git(
                sibling,
                "config",
                "--worktree",
                "hook.skillset-project.enabled",
                "false",
            )
            self.assertTrue(
                project.hook_config_errors(context, registered=True, enabling=True)
            )
            self.assertEqual(
                project.hook_config_errors(context, registered=True, enabling=False), ()
            )
            project.remove_hook(context)
        self.assertEqual(
            self.git(
                sibling,
                "config",
                "--worktree",
                "--get",
                "hook.skillset-project.enabled",
            ).stdout,
            "false\n",
        )

    def test_project_hook_config_named_disable_local_global_and_command_scopes(self):
        from skillset import project

        self.require_native_hooks()
        for scope in ("local", "global", "command"):
            with self.subTest(scope=scope):
                repository = self.new_repository(scope)
                inherited = self.sandbox / (scope + "-config")
                inherited.write_text('[hook "skillset-project"]\n enabled = false\n')
                extra = {}
                if scope == "global":
                    extra["GIT_CONFIG_GLOBAL"] = str(inherited)
                elif scope == "command":
                    extra.update(
                        GIT_CONFIG_COUNT="1",
                        GIT_CONFIG_KEY_0="hook.skillset-project.enabled",
                        GIT_CONFIG_VALUE_0="false",
                    )
                else:
                    self.git(
                        repository,
                        "config",
                        "--local",
                        "hook.skillset-project.enabled",
                        "false",
                    )
                with self.git_version("git version 2.54.0", extra):
                    context = project.discover(repository)
                    project.install_hook(context)
                    before = (context.common_dir / "config").read_bytes()
                    environment_before = os.environ.copy()
                    self.assertTrue(
                        project.hook_config_errors(
                            context, registered=True, enabling=True
                        )
                    )
                    self.assertEqual(
                        project.hook_config_errors(
                            context, registered=True, enabling=False
                        ),
                        (),
                    )
                    self.assertFalse(project.hook_is_complete(context))
                    self.assertEqual(
                        (context.common_dir / "config").read_bytes(), before
                    )
                    self.assertEqual(os.environ, environment_before)
                    project.remove_hook(context)
                self.assertEqual(
                    inherited.read_text(),
                    '[hook "skillset-project"]\n enabled = false\n',
                )

    def test_project_hook_config_worktree_only_and_command_scope_owned_values_conflict(
        self,
    ):
        from skillset import project

        self.require_native_hooks()
        repository = self.new_repository()
        self.git(repository, "config", "--local", "extensions.worktreeConfig", "true")
        self.git(
            repository,
            "config",
            "--worktree",
            "hook.skillset-project.command",
            project.HOOK_COMMAND,
        )
        self.git(
            repository,
            "config",
            "--worktree",
            "hook.skillset-project.event",
            "post-checkout",
        )
        config = repository / ".git/config.worktree"
        before = config.read_bytes()
        with self.git_version("git version 2.54.0"):
            context = project.discover(repository)
            self.assertTrue(
                project.hook_config_errors(context, registered=True, enabling=False)
            )
        self.assertEqual(config.read_bytes(), before)
        self.git(
            repository,
            "config",
            "--worktree",
            "--remove-section",
            "hook.skillset-project",
        )
        extra = {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "hook.skillset-project.command",
            "GIT_CONFIG_VALUE_0": project.HOOK_COMMAND,
            "GIT_CONFIG_KEY_1": "hook.skillset-project.event",
            "GIT_CONFIG_VALUE_1": "post-checkout",
        }
        with self.git_version("git version 2.54.0", extra):
            environment_before = os.environ.copy()
            self.assertTrue(
                project.hook_config_errors(context, registered=True, enabling=True)
            )
            self.assertEqual(os.environ, environment_before)

    def test_project_hook_config_orphan_control_conflicts_and_effective_enabled_wins(
        self,
    ):
        from skillset import project

        self.require_native_hooks()
        repository = self.new_repository()
        inherited = self.sandbox / "control config"
        inherited.write_text('[hook "skillset-project"]\n enabled = false\n')
        with self.git_version(
            "git version 2.54.0", {"GIT_CONFIG_GLOBAL": str(inherited)}
        ):
            context = project.discover(repository)
            self.assertTrue(
                project.hook_config_errors(context, registered=False, enabling=False)
            )
            project.install_hook(context)
            self.git(
                repository, "config", "--local", "hook.skillset-project.enabled", "true"
            )
            self.assertEqual(
                project.hook_config_errors(context, registered=True, enabling=True), ()
            )
            self.assertTrue(project.hook_is_complete(context))

    def test_codex_project_operation_first_enable_refuses_effective_event_disable(self):
        result = self.git(self.home, "--version")
        version = re.search(r"git version (\d+)\.(\d+)", result.stdout)
        if not version or tuple(map(int, version.groups())) < (2, 55):
            self.skipTest("event-wide hook controls require Git 2.55 or newer")
        self.make_managed_layout(self.home)
        for scope in ("local", "global", "command", "worktree"):
            with self.subTest(scope=scope):
                repo = self.new_repository("a-" + scope)
                sibling = self.sandbox / ("z-" + scope)
                self.git(repo, "worktree", "add", "--detach", str(sibling))
                inherited = self.sandbox / (scope + "-event-config")
                inherited.write_text('[hook "post-checkout"]\n enabled = false\n')
                extra = {}
                if scope == "global":
                    extra["GIT_CONFIG_GLOBAL"] = str(inherited)
                elif scope == "command":
                    extra.update(
                        GIT_CONFIG_COUNT="1",
                        GIT_CONFIG_KEY_0="hook.post-checkout.enabled",
                        GIT_CONFIG_VALUE_0="false",
                    )
                elif scope == "worktree":
                    self.git(
                        repo, "config", "--local", "extensions.worktreeConfig", "true"
                    )
                    self.git(
                        sibling,
                        "config",
                        "--worktree",
                        "hook.post-checkout.enabled",
                        "false",
                    )
                else:
                    self.git(
                        repo, "config", "--local", "hook.post-checkout.enabled", "false"
                    )
                self.assertEqual(
                    self.run_cli_in_process(
                        "codex", "enable", "default", "--local", cwd=repo
                    ).returncode,
                    0,
                )
                before = tuple(
                    self.filesystem_snapshot(path)
                    for path in (self.home, repo, sibling, inherited)
                )
                result = self.run_cli_in_process(
                    "codex",
                    "enable",
                    "default",
                    "--project",
                    cwd=repo,
                    extra_environment=self.git_environment(extra),
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(
                    "project hook is disabled: hook.post-checkout.enabled",
                    result.stderr,
                )
                self.assertFalse((repo / ".git/project-skillsets.json").exists())
                self.assertEqual(
                    tuple(
                        self.filesystem_snapshot(path)
                        for path in (self.home, repo, sibling, inherited)
                    ),
                    before,
                )

    def test_project_hook_config_first_enable_event_control_version_boundary(self):
        from skillset import project

        repo = self.new_repository()
        self.git(repo, "config", "--local", "hook.post-checkout.enabled", "false")
        before = self.filesystem_snapshot(repo)
        for version, disabled in (
            ("git version 2.54.0", False),
            ("git version 2.55.0", True),
        ):
            with self.subTest(version=version), self.git_version(version):
                context = project.discover(repo)
                errors = project.hook_config_errors(
                    context, registered=False, enabling=True
                )
                self.assertEqual(bool(errors), disabled)
                if disabled:
                    self.assertIn("hook.post-checkout.enabled", "\n".join(errors))
                self.assertEqual(self.filesystem_snapshot(repo), before)

    def test_project_hook_config_event_disable_when_supported(self):
        from skillset import project

        self.require_native_hooks()
        repository = self.new_repository()
        context = self.register_project_hook(repository)
        self.git(repository, "config", "--local", "hook.post-checkout.enabled", "false")
        listing = self.git(repository, "hook", "list", "--show-scope", "post-checkout")
        if "event-disabled" not in listing.stdout:
            self.skipTest("installed Git does not support event-wide disabling")
        before = (context.common_dir / "config").read_bytes()
        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            self.assertTrue(
                project.hook_config_errors(context, registered=True, enabling=True)
            )
            self.assertEqual(
                project.hook_config_errors(context, registered=True, enabling=False), ()
            )
            self.assertFalse(project.hook_is_complete(context))
            self.assertEqual((context.common_dir / "config").read_bytes(), before)
            project.remove_hook(context)
        self.assertEqual(
            self.git(
                repository, "config", "--get", "hook.post-checkout.enabled"
            ).stdout,
            "false\n",
        )
