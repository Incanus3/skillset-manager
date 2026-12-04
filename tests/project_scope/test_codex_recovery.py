import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from unittest import mock

from tests.support import LIBRARY_ROOT, SkillsetTestCase

from skillset.errors import OperationalError


class CodexProjectRecoveryTests(SkillsetTestCase):
    def test_codex_project_operation_registration_replace_failure_has_no_config_or_links(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        before = (repo / ".git/config").read_bytes()
        with mock.patch(
            "skillset.project.os.replace", side_effect=OSError("replace denied")
        ):
            result = self.project_operation("enable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("replace denied", result.stderr)
        self.assertFalse((repo / ".git/project-skillsets.json").exists())
        self.assertEqual(list((repo / ".git").glob(".project-skillsets.json.*")), [])
        self.assertEqual((repo / ".git/config").read_bytes(), before)
        self.assertFalse((repo / ".codex").exists())
        retry = self.project_operation("enable", "default", repo)
        self.assertEqual(retry.returncode, 0, retry.stderr)

    def test_codex_project_operation_config_failure_retains_intent_and_repairs_in_order(
        self,
    ):
        self.require_native_hooks()
        from skillset import project

        self.make_managed_layout(self.home)
        original_git = project._git
        for failed_key in ("command", "event"):
            with self.subTest(failed_key=failed_key):
                repo = self.new_repository(failed_key)

                def fail_setting(cwd, *arguments, key=failed_key, **kwargs):
                    if arguments[:3] == (
                        "config",
                        "--local",
                        "hook.skillset-project." + key,
                    ):
                        raise OperationalError("config write denied")
                    return original_git(cwd, *arguments, **kwargs)

                with mock.patch("skillset.project._git", side_effect=fail_setting):
                    result = self.project_operation("enable", "default", repo)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("config write denied", result.stderr)
                self.assertEqual(
                    json.loads((repo / ".git/project-skillsets.json").read_text()),
                    {"version": 1, "names": ["default"]},
                )
                self.assertFalse((repo / ".codex").exists())
                command = self.git(
                    repo,
                    "config",
                    "--local",
                    "--get",
                    "hook.skillset-project.command",
                    check=False,
                )
                self.assertEqual(
                    command.returncode, 1 if failed_key == "command" else 0
                )
                self.assertEqual(
                    self.git(
                        repo,
                        "config",
                        "--local",
                        "--get",
                        "hook.skillset-project.event",
                        check=False,
                    ).returncode,
                    1,
                )
                retry = self.project_operation("enable", "default", repo)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertTrue((repo / ".codex/skills/default").is_symlink())

    def test_codex_project_operation_link_failures_report_every_path_and_repair_all_names(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository("a-repo")
        sibling = self.sandbox / "z-linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.assertEqual(
            self.project_operation("enable", "personal", repo).returncode, 0
        )
        original_symlink = os.symlink

        def fail_default(target, link, *args, **kwargs):
            if Path(link).name == "default":
                raise OSError("link denied\n\x1b[31m")
            return original_symlink(target, link, *args, **kwargs)

        with mock.patch("skillset.codex.os.symlink", side_effect=fail_default):
            result = self.project_operation("enable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("\x1b", result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 2)
        for worktree in (repo, sibling):
            self.assertIn(str(worktree / ".codex/skills/default"), result.stderr)
            self.assertTrue((worktree / ".codex/skills/personal").is_symlink())
            self.assertFalse(os.path.lexists(worktree / ".codex/skills/default"))
        self.assertTrue(
            all(line.startswith("skillset: ") for line in result.stderr.splitlines())
        )
        self.assertEqual(
            json.loads((repo / ".git/project-skillsets.json").read_text()),
            {"version": 1, "names": ["default", "personal"]},
        )
        retry = self.project_operation("enable", "default", sibling)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        for worktree in (repo, sibling):
            self.assertTrue((worktree / ".codex/skills/default").is_symlink())

    def test_codex_project_operation_readlink_failure_retains_registration_and_retries(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        original_readlink = os.readlink
        for multiple in (False, True):
            with self.subTest(multiple=multiple):
                repo = self.new_repository("a-readlink-" + str(multiple))
                siblings = tuple(
                    self.sandbox / (prefix + "-readlink-" + str(multiple))
                    for prefix in ("b", "z")
                )
                for sibling in siblings:
                    self.git(repo, "worktree", "add", "--detach", str(sibling))
                names = ("default", "personal") if multiple else ("default",)
                for name in names:
                    self.assertEqual(
                        self.project_operation("enable", name, repo).returncode, 0
                    )
                registry = repo / ".git/project-skillsets.json"
                registration = registry.read_bytes()
                config = (repo / ".git/config").read_bytes()
                failed = siblings[0] / ".codex/skills/default"

                def refuse_readlink(path, *args, failed_path=failed, **kwargs):
                    if Path(path) == failed_path:
                        raise PermissionError("link inspection denied")
                    return original_readlink(path, *args, **kwargs)

                with mock.patch("os.readlink", side_effect=refuse_readlink):
                    result = self.project_operation("disable", "default", repo)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(str(failed), result.stderr)
                self.assertIn("link inspection denied", result.stderr)
                self.assertEqual(registry.read_bytes(), registration)
                self.assertTrue(failed.is_symlink())
                for worktree in (repo, siblings[1]):
                    self.assertFalse(
                        os.path.lexists(worktree / ".codex/skills/default")
                    )
                self._check_codex_disable_retry_after_readlink_failure(
                    repo, siblings, registry, config, multiple
                )

    def _check_codex_disable_retry_after_readlink_failure(
        self, repo, siblings, registry, config, multiple
    ):
        if multiple:
            self.assertEqual((repo / ".git/config").read_bytes(), config)
            for worktree in (repo, *siblings):
                self.assertTrue((worktree / ".codex/skills/personal").is_symlink())
        else:
            self.assertEqual(
                self.git(
                    repo, "config", "--get", "hook.skillset-project.event", check=False
                ).returncode,
                1,
            )
        retry = self.project_operation("disable", "default", repo)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        for worktree in (repo, *siblings):
            self.assertFalse(os.path.lexists(worktree / ".codex/skills/default"))
        if multiple:
            self.assertEqual(json.loads(registry.read_text())["names"], ["personal"])
        else:
            self.assertFalse(registry.exists())

    def test_codex_project_operation_container_inspection_failure_is_not_absence(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        original_lstat = Path.lstat
        for multiple in (False, True):
            for container, error in (
                (".codex", PermissionError("container access denied")),
                (".codex/skills", OSError("container read failed")),
            ):
                with self.subTest(multiple=multiple, container=container):
                    repo = self.new_repository(
                        "container-" + str(multiple) + "-" + container.replace("/", "-")
                    )
                    for name in ("default", "personal") if multiple else ("default",):
                        self.assertEqual(
                            self.project_operation("enable", name, repo).returncode, 0
                        )
                    failed = repo / container
                    before = (
                        self.filesystem_snapshot(self.home),
                        self.filesystem_snapshot(repo),
                    )

                    def refuse_lstat(
                        path, *args, failed_path=failed, failure=error, **kwargs
                    ):
                        if Path(path) == failed_path:
                            raise failure
                        return original_lstat(path, *args, **kwargs)

                    with mock.patch.object(
                        Path, "lstat", autospec=True, side_effect=refuse_lstat
                    ):
                        result = self.project_operation("disable", "default", repo)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(str(failed), result.stderr)
                    self.assertIn(str(error), result.stderr)
                    self.assertEqual(
                        (
                            self.filesystem_snapshot(self.home),
                            self.filesystem_snapshot(repo),
                        ),
                        before,
                    )
                    retry = self.project_operation("disable", "default", repo)
                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    self.assertFalse(os.path.lexists(repo / ".codex/skills/default"))

    def test_codex_projection_removal_inspection_error_continues_other_names(self):
        self.require_native_hooks()
        from skillset import codex

        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository()
        for name in ("default", "personal"):
            self.assertEqual(self.project_operation("enable", name, repo).returncode, 0)
        failed = repo / ".codex/skills/default"
        original_readlink = os.readlink

        def refuse_readlink(path, *args, **kwargs):
            if Path(path) == failed:
                raise OSError("link read failed")
            return original_readlink(path, *args, **kwargs)

        with mock.patch("os.readlink", side_effect=refuse_readlink):
            errors = codex.reconcile_at(
                self.root, ("default", "personal"), repo, removing=True
            )
        self.assertEqual(len(errors), 1)
        self.assertIn(str(failed), errors[0])
        self.assertIn("link read failed", errors[0])
        self.assertTrue(failed.is_symlink())
        self.assertFalse(os.path.lexists(repo / ".codex/skills/personal"))
        self.assertEqual(
            codex.reconcile_at(self.root, ("default", "personal"), repo, removing=True),
            (),
        )
        self.assertFalse(os.path.lexists(failed))

    def test_codex_project_operation_last_name_unlink_failure_retains_registration_with_hook_absent(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository("a-repo")
        sibling = self.sandbox / "z-linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
        registry = repo / ".git/project-skillsets.json"
        before = registry.read_bytes()
        original_unlink = Path.unlink

        def fail_link(path, *args, **kwargs):
            if path == sibling / ".codex/skills/default":
                raise OSError("unlink denied")
            return original_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", fail_link):
            result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(str(sibling / ".codex/skills/default"), result.stderr)
        self.assertEqual(registry.read_bytes(), before)
        self.assertFalse(os.path.lexists(repo / ".codex/skills/default"))
        self.assertTrue((sibling / ".codex/skills/default").is_symlink())
        for key in ("event", "command"):
            self.assertEqual(
                self.git(
                    repo,
                    "config",
                    "--local",
                    "--get",
                    "hook.skillset-project." + key,
                    check=False,
                ).returncode,
                1,
            )
        # Both supported recovery choices operate on the retained intent.
        repaired = self.project_operation("enable", "default", repo)
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertTrue((repo / ".codex/skills/default").is_symlink())
        with mock.patch.object(Path, "unlink", fail_link):
            result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        retry = self.project_operation("disable", "default", sibling)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertFalse(registry.exists())
        self.assertFalse(os.path.lexists(sibling / ".codex/skills/default"))

    def test_codex_project_operation_unlink_failures_continue_with_another_name_and_checkout_recreates(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository("a-repo")
        second = self.sandbox / "b-linked"
        third = self.sandbox / "z-linked"
        for worktree in (second, third):
            self.git(repo, "worktree", "add", "--detach", str(worktree))
        for name in ("default", "personal"):
            self.assertEqual(self.project_operation("enable", name, repo).returncode, 0)
        registry = repo / ".git/project-skillsets.json"
        before = registry.read_bytes()
        config = (repo / ".git/config").read_bytes()
        original_unlink = Path.unlink

        def fail_link(path, *args, **kwargs):
            if path in (
                second / ".codex/skills/default",
                third / ".codex/skills/default",
            ):
                raise OSError("unlink denied")
            return original_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", fail_link):
            result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 2)
        for worktree in (second, third):
            self.assertIn(str(worktree / ".codex/skills/default"), result.stderr)
        self.assertFalse(os.path.lexists(repo / ".codex/skills/default"))
        self.assertEqual(registry.read_bytes(), before)
        self.assertEqual((repo / ".git/config").read_bytes(), config)
        self.git(repo, "checkout", "--detach", "HEAD")
        self.assertTrue((repo / ".codex/skills/default").is_symlink())
        retry = self.project_operation("disable", "default", repo)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(
            json.loads(registry.read_text()), {"version": 1, "names": ["personal"]}
        )
        for worktree in (repo, second, third):
            self.assertFalse(os.path.lexists(worktree / ".codex/skills/default"))
            self.assertTrue((worktree / ".codex/skills/personal").is_symlink())

    def test_codex_project_operation_final_registration_removal_failure_is_recoverable(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
        registry = repo / ".git/project-skillsets.json"
        before = registry.read_bytes()
        original_unlink = Path.unlink

        def fail_registry(path, *args, **kwargs):
            if path == registry:
                raise OSError("registration removal denied")
            return original_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", fail_registry):
            result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("registration removal denied", result.stderr)
        self.assertEqual(registry.read_bytes(), before)
        self.assertFalse(os.path.lexists(repo / ".codex/skills/default"))
        self.assertEqual(
            self.git(
                repo,
                "config",
                "--local",
                "--get",
                "hook.skillset-project.event",
                check=False,
            ).returncode,
            1,
        )
        retry = self.project_operation("disable", "default", repo)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertFalse(registry.exists())

    def test_codex_project_operation_hook_removal_stops_invocation_before_link_cleanup(
        self,
    ):
        self.require_native_hooks()
        from skillset import project

        self.make_managed_layout(self.home)
        original_git = project._git
        for failed_key in ("event", "command"):
            with self.subTest(failed_key=failed_key):
                repo = self.new_repository(failed_key)
                self.assertEqual(
                    self.project_operation("enable", "default", repo).returncode, 0
                )
                registry = repo / ".git/project-skillsets.json"
                before = registry.read_bytes()

                def fail_removal(cwd, *arguments, key=failed_key, **kwargs):
                    if arguments == (
                        "config",
                        "--local",
                        "--unset-all",
                        "hook.skillset-project." + key,
                    ):
                        raise OperationalError("config removal denied")
                    return original_git(cwd, *arguments, **kwargs)

                with mock.patch("skillset.project._git", side_effect=fail_removal):
                    result = self.project_operation("disable", "default", repo)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("config removal denied", result.stderr)
                self.assertEqual(registry.read_bytes(), before)
                self.assertTrue((repo / ".codex/skills/default").is_symlink())
                event = self.git(
                    repo,
                    "config",
                    "--local",
                    "--get",
                    "hook.skillset-project.event",
                    check=False,
                )
                self.assertEqual(event.returncode, 0 if failed_key == "event" else 1)
                self.assertEqual(
                    self.git(
                        repo,
                        "config",
                        "--local",
                        "--get",
                        "hook.skillset-project.command",
                    ).returncode,
                    0,
                )
                retry = self.project_operation("disable", "default", repo)
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertFalse(registry.exists())

    def test_codex_project_operation_remaining_registration_replace_failure_retains_names_and_hook(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        repo = self.new_repository()
        for name in ("default", "personal"):
            self.assertEqual(self.project_operation("enable", name, repo).returncode, 0)
        registry = repo / ".git/project-skillsets.json"
        before = registry.read_bytes()
        config = (repo / ".git/config").read_bytes()
        with mock.patch(
            "skillset.project.os.replace", side_effect=OSError("replacement denied")
        ):
            result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("replacement denied", result.stderr)
        self.assertEqual(registry.read_bytes(), before)
        self.assertEqual((repo / ".git/config").read_bytes(), config)
        self.assertFalse(os.path.lexists(repo / ".codex/skills/default"))
        self.assertTrue((repo / ".codex/skills/personal").is_symlink())
        self.assertEqual(list((repo / ".git").glob(".project-skillsets.json.*")), [])
        self.git(repo, "checkout", "--detach", "HEAD")
        self.assertTrue((repo / ".codex/skills/default").is_symlink())
        retry = self.project_operation("disable", "default", repo)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(
            json.loads(registry.read_text()), {"version": 1, "names": ["personal"]}
        )

    def test_codex_project_operation_container_failure_continues_to_later_worktree(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository("a-repo")
        sibling = self.sandbox / "z-linked"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        original_mkdir = Path.mkdir

        def fail_container(path, *args, **kwargs):
            if path == repo / ".codex":
                raise OSError("container denied")
            return original_mkdir(path, *args, **kwargs)

        with mock.patch.object(Path, "mkdir", fail_container):
            result = self.project_operation("enable", "default", repo)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(str(repo / ".codex"), result.stderr)
        self.assertFalse((repo / ".codex").exists())
        self.assertTrue((sibling / ".codex/skills/default").is_symlink())
        self.assertEqual(
            json.loads((repo / ".git/project-skillsets.json").read_text()),
            {"version": 1, "names": ["default"]},
        )
        retry = self.project_operation("enable", "default", repo)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertTrue((repo / ".codex/skills/default").is_symlink())

    def test_codex_project_operation_keyboard_interrupt_retains_ordered_recovery_state(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        with mock.patch("skillset.project.install_hook", side_effect=KeyboardInterrupt):
            result = self.project_operation("enable", "default", repo)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(result.stderr, "skillset: interrupted\n")
        registry = repo / ".git/project-skillsets.json"
        self.assertEqual(
            json.loads(registry.read_text()), {"version": 1, "names": ["default"]}
        )
        self.assertFalse((repo / ".codex").exists())
        self.assertEqual(
            self.git(
                repo,
                "config",
                "--local",
                "--get",
                "hook.skillset-project.command",
                check=False,
            ).returncode,
            1,
        )
        self.assertEqual(
            self.project_operation("enable", "default", repo).returncode, 0
        )
        with mock.patch("skillset.codex.reconcile_at", side_effect=KeyboardInterrupt):
            result = self.project_operation("disable", "default", repo)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertTrue(registry.exists())
        self.assertTrue((repo / ".codex/skills/default").is_symlink())
        for key in ("event", "command"):
            self.assertEqual(
                self.git(
                    repo,
                    "config",
                    "--local",
                    "--get",
                    "hook.skillset-project." + key,
                    check=False,
                ).returncode,
                1,
            )
        retry = self.project_operation("disable", "default", repo)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertFalse(registry.exists())

    def test_codex_project_operation_real_sigint_after_registration_recovers(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        marker = self.sandbox / "install-boundary"
        registry = repo / ".git/project-skillsets.json"
        script = textwrap.dedent("""\
            import signal
            import sys
            from pathlib import Path
            sys.path.insert(0, sys.argv[1])
            from skillset import cli, project
            marker = Path(sys.argv[2])
            def wait_before_install(context, *, cwd=None, harness=project.CODEX):
                marker.write_text('ready')
                signal.pause()
            project.install_hook = wait_before_install
            sys.argv = ['skillset', 'codex', 'enable', 'default', '--project']
            sys.exit(cli.main())
        """)
        process = subprocess.Popen(
            [sys.executable, "-c", script, str(LIBRARY_ROOT), str(marker)],
            cwd=repo,
            env=self.git_environment(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 5
            while not (registry.exists() and marker.exists()):
                if process.poll() is not None or time.monotonic() >= deadline:
                    self.fail("child did not reach registration boundary")
                time.sleep(0.01)
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 130, stderr)
            self.assertEqual(stdout, "")
            self.assertEqual(stderr, "skillset: interrupted\n")
            self.assertEqual(
                json.loads(registry.read_text()), {"version": 1, "names": ["default"]}
            )
            self.assertFalse((repo / ".codex").exists())
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)
        self._check_retry_after_project_registration_interrupt(repo)
        self.assertFalse(registry.exists())

    def _check_retry_after_project_registration_interrupt(self, repo):
        retry = self.run_cli(
            "codex",
            "enable",
            "default",
            "--project",
            cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertTrue((repo / ".codex/skills/default").is_symlink())
        removed = self.project_operation("disable", "default", repo)
        self.assertEqual(removed.returncode, 0, removed.stderr)
