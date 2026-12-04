import json
import os
import shutil
import sys
import textwrap

from tests.support import SkillsetTestCase


class CodexProjectWorktreesTests(SkillsetTestCase):
    def test_project_compatibility_checkout_and_no_checkout_creation(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        enabled = self.run_cli(
            "codex",
            "enable",
            "default",
            "--project",
            cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        ordinary = self.sandbox / "ordinary"
        self.git(repo, "worktree", "add", "--detach", str(ordinary))
        self.assertTrue((ordinary / ".codex/skills/default").is_symlink())
        prepared = self.sandbox / "prepared"
        self.git(repo, "worktree", "add", "--detach", "--no-checkout", str(prepared))
        self.assertFalse(os.path.lexists(prepared / ".codex/skills/default"))
        self.git(prepared, "checkout", "--detach", "HEAD")
        self.assertTrue((prepared / ".codex/skills/default").is_symlink())
        repair = self.sandbox / "repair"
        self.git(repo, "worktree", "add", "--detach", "--no-checkout", str(repair))
        self.assertFalse(os.path.lexists(repair / ".codex/skills/default"))
        repeated = self.project_operation("enable", "default", repo)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertTrue((repair / ".codex/skills/default").is_symlink())

    def test_project_compatibility_locked_detached_and_bare_linked_worktrees(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        source = self.new_repository("source")
        bare = self.sandbox / "bare.git"
        self.git(source, "clone", "--bare", str(source), str(bare))
        linked = self.sandbox / "linked"
        self.git(bare, "worktree", "add", "--detach", str(linked))
        self.git(bare, "worktree", "lock", "--reason", "operator lock", str(linked))
        locked = bare / "worktrees/linked/locked"
        before = locked.read_bytes()
        result = self.project_operation("enable", "default", linked)
        self.assertEqual(result.returncode, 0, result.stderr)
        future = self.sandbox / "future"
        self.git(bare, "worktree", "add", "--detach", str(future))
        for path in (linked, future):
            self.assertTrue((path / ".codex/skills/default").is_symlink())
            self.assertEqual(
                self.git(path, "symbolic-ref", "-q", "HEAD", check=False).returncode, 1
            )
        self.assertFalse((bare / ".codex").exists())
        self.assertFalse((source / ".codex").exists())
        cleared = self.project_operation("disable", "default", linked)
        self.assertEqual(cleared.returncode, 0, cleared.stderr)
        self.assertEqual(locked.read_bytes(), before)
        self.assertFalse((bare / "project-skillsets.json").exists())

    def test_project_compatibility_submodule_registration_is_independent(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        parent = self.new_repository("parent")
        source = self.new_repository("module-source")
        self.git(
            parent,
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            str(source),
            "module",
        )
        self.git(parent, "commit", "-qm", "add module")
        module = parent / "module"
        enabled = self.project_operation("enable", "default", module)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        sibling = self.sandbox / "module-linked"
        self.git(module, "worktree", "add", "--detach", str(sibling))
        self.assertTrue((sibling / ".codex/skills/default").is_symlink())
        self.assertTrue((module / ".codex/skills/default").is_symlink())
        for unrelated in (parent, source):
            self.assertFalse((unrelated / ".codex").exists())
            self.assertFalse((unrelated / ".git/project-skillsets.json").exists())
        listed = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            cwd=sibling,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout, "default\n")
        disabled = self.project_operation("disable", "default", sibling)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertFalse(
            (parent / ".git/modules/module/project-skillsets.json").exists()
        )

    def test_project_compatibility_worktree_move_remove_and_clone_relocation(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        enabled = self.project_operation("enable", "default", repo)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        original = self.sandbox / "original"
        moved = self.sandbox / "moved"
        self.git(repo, "worktree", "add", "--detach", str(original))
        self.git(repo, "worktree", "move", str(original), str(moved))
        self.assertFalse(original.exists())
        self.assertTrue((moved / ".codex/skills/default").is_symlink())
        listed = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            cwd=moved,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(listed.returncode, 0, listed.stderr)
        # The generated links are untracked fixture content; force is intentional.
        self.git(repo, "worktree", "remove", "--force", str(moved))
        self.assertFalse(moved.exists())
        self.assertNotIn(
            str(moved), self.git(repo, "worktree", "list", "--porcelain").stdout
        )
        command = self.git(
            repo, "config", "--local", "--get", "hook.skillset-project.command"
        ).stdout
        registry = (repo / ".git/project-skillsets.json").read_bytes()
        self.assertNotIn(str(self.sandbox), command)
        relocated = self.sandbox / "relocated-clone"
        repo.rename(relocated)
        future = self.sandbox / "after-relocation"
        self.git(relocated, "worktree", "add", "--detach", str(future))
        self.assertTrue((future / ".codex/skills/default").is_symlink())
        self.assertEqual(
            (relocated / ".git/project-skillsets.json").read_bytes(), registry
        )
        self.assertEqual(
            self.git(
                relocated, "config", "--local", "--get", "hook.skillset-project.command"
            ).stdout,
            command,
        )
        disabled = self.project_operation("disable", "default", future)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        for root in (relocated, future):
            self.assertFalse(os.path.lexists(root / ".codex/skills/default"))

    def test_project_compatibility_manual_move_and_missing_inventory_require_git_repair(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        for missing in (False, True):
            with self.subTest(missing=missing):
                repo = self.new_repository(f"repo-{missing}")
                sibling = self.sandbox / f"linked-{missing}"
                self.git(repo, "worktree", "add", "--detach", str(sibling))
                self.git(
                    repo, "worktree", "lock", "--reason", "keep inventory", str(sibling)
                )
                self.assertEqual(
                    self.project_operation("enable", "default", repo).returncode, 0
                )
                relocated = self.sandbox / f"manual-{missing}"
                sibling.rename(relocated)
                if missing:
                    shutil.rmtree(relocated)
                inventory = self.filesystem_snapshot(repo / ".git/worktrees")
                registry = (repo / ".git/project-skillsets.json").read_bytes()
                config = (repo / ".git/config").read_bytes()
                for operation, name in (("enable", "personal"), ("disable", "default")):
                    result = self.project_operation(operation, name, repo)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("cannot inspect registered worktree", result.stderr)
                    self.assertIn(str(sibling), result.stderr)
                    self.assertEqual(
                        self.filesystem_snapshot(repo / ".git/worktrees"), inventory
                    )
                    self.assertEqual(
                        (repo / ".git/project-skillsets.json").read_bytes(), registry
                    )
                    self.assertEqual((repo / ".git/config").read_bytes(), config)
                    self.assertTrue((repo / ".codex/skills/default").is_symlink())
                    self.assertFalse(os.path.lexists(repo / ".codex/skills/personal"))
                if not missing:
                    self.git(repo, "worktree", "repair", str(relocated))
                    repaired = self.project_operation("disable", "default", repo)
                    self.assertEqual(repaired.returncode, 0, repaired.stderr)
                    self.assertTrue(
                        (repo / f".git/worktrees/linked-{missing}/locked").exists()
                    )

    def test_project_compatibility_traditional_hook_and_hooks_path_keep_arguments_and_files(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        for custom in (False, True):
            with self.subTest(custom=custom):
                repo = self.new_repository(f"repo-{custom}")
                hooks = repo / ("custom-hooks" if custom else ".git/hooks")
                hooks.mkdir(exist_ok=True)
                log = self.sandbox / f"hook-{custom}.json"
                hook = hooks / "post-checkout"
                hook.write_text(
                    f"#!{sys.executable}\nimport json,os,sys\nfrom pathlib import Path\n"
                    f"Path({str(log)!r}).write_text(json.dumps([os.getcwd(), sys.argv[1:], "
                    "Path('.codex/skills/default').is_symlink()]))\n"
                )
                hook.chmod(0o755)
                unused = repo / ".git/hooks/post-checkout"
                if custom:
                    unused.write_text("#!/bin/sh\nexit 29\n")
                    self.git(repo, "config", "--local", "core.hooksPath", str(hooks))
                before = {path: path.read_bytes() for path in (hook, unused)}
                enabled = self.project_operation("enable", "default", repo)
                self.assertEqual(enabled.returncode, 0, enabled.stderr)
                sibling = self.sandbox / f"linked-{custom}"
                self.git(repo, "worktree", "add", "--detach", str(sibling))
                head = self.git(repo, "rev-parse", "HEAD").stdout.strip()
                self.assertEqual(
                    json.loads(log.read_text()),
                    [str(sibling), ["0" * 40, head, "1"], True],
                )
                disabled = self.project_operation("disable", "default", repo)
                self.assertEqual(disabled.returncode, 0, disabled.stderr)
                for path, contents in before.items():
                    self.assertEqual(path.read_bytes(), contents)
                configured = self.git(
                    repo, "config", "--local", "--get", "core.hooksPath", check=False
                )
                self.assertEqual(
                    configured.stdout.strip(), str(hooks) if custom else ""
                )

    def test_project_compatibility_gitbutler_hook_restore_and_remove_lifecycle(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        # Reproduce the inspected managed marker, branch detection, user chaining,
        # restoration and self-removal; no GitButler process or live hook is used.
        managed = textwrap.dedent("""\
            #!/bin/sh
            # GITBUTLER_MANAGED_HOOK_V1
            HOOKS_DIR=$(dirname "$0")
            if [ "$3" = 1 ]; then
                NEW_BRANCH=$(git symbolic-ref --short HEAD 2>/dev/null)
                PREV_BRANCH=$(git name-rev --name-only "$1" 2>/dev/null | sed 's|^remotes/||')
                if echo "$PREV_BRANCH" | grep -q 'gitbutler/workspace'; then
                    if [ "$NEW_BRANCH" != 'gitbutler/workspace' ]; then
                        if [ -x "$HOOKS_DIR/post-checkout-user" ]; then
                            "$HOOKS_DIR/post-checkout-user" "$@"
                            mv "$HOOKS_DIR/post-checkout-user" "$HOOKS_DIR/post-checkout"
                        elif grep -q GITBUTLER_MANAGED_HOOK_V1 "$HOOKS_DIR/post-checkout"; then
                            rm "$HOOKS_DIR/post-checkout"
                        fi
                        exit 0
                    fi
                fi
            fi
            if [ -x "$HOOKS_DIR/post-checkout-user" ]; then
                exec "$HOOKS_DIR/post-checkout-user" "$@"
            fi
            exit 0
        """)
        for restore in (False, True):
            with self.subTest(restore=restore):
                self._check_gitbutler_hook_after_checkout(managed, restore)

    def _check_gitbutler_hook_after_checkout(self, managed, restore):
        repo = self.new_repository(f"repo-{restore}")
        seed = self.git(repo, "rev-parse", "HEAD").stdout.strip()
        self.git(repo, "checkout", "-qb", "gitbutler/workspace")
        self.git(repo, "commit", "--allow-empty", "-qm", "workspace")
        hook = repo / ".git/hooks/post-checkout"
        hook.write_text(managed)
        hook.chmod(0o755)
        log = self.sandbox / f"user-{restore}.json"
        user = hook.with_name("post-checkout-user")
        if restore:
            user.write_text(
                f"#!{sys.executable}\nimport json,sys\nfrom pathlib import Path\n"
                f"Path({str(log)!r}).write_text(json.dumps(sys.argv[1:]))\n"
            )
            user.chmod(0o755)
            user_bytes = user.read_bytes()
        enabled = self.project_operation("enable", "default", repo)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        owned = self.git(
            repo, "config", "--local", "--get-regexp", r"^hook\.skillset-project\."
        ).stdout
        old = self.git(repo, "rev-parse", "HEAD").stdout.strip()
        (repo / ".codex/skills/default").unlink()
        self.git(repo, "checkout", "--detach", seed)
        self.assertTrue((repo / ".codex/skills/default").is_symlink())
        if restore:
            self.assertEqual(hook.read_bytes(), user_bytes)
            self.assertFalse(user.exists())
            self.assertEqual(json.loads(log.read_text()), [old, seed, "1"])
        else:
            self.assertFalse(hook.exists())
        self._check_gitbutler_sibling_hook_with_failing_hook(
            repo, restore, owned, old, seed
        )

    def _check_gitbutler_sibling_hook_with_failing_hook(
        self, repo, restore, owned, old, seed
    ):
        sibling = self.sandbox / f"after-{restore}"
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        self.assertTrue((sibling / ".codex/skills/default").is_symlink())
        self.assertEqual(
            self.git(
                repo, "config", "--local", "--get-regexp", r"^hook\.skillset-project\."
            ).stdout,
            owned,
        )
        self.git(
            repo,
            "config",
            "--local",
            "hook.other.command",
            "other() { return 7; }; other",
        )
        self.git(repo, "config", "--local", "hook.other.event", "post-checkout")
        (sibling / ".codex/skills/default").unlink()
        failed = self.git(
            sibling, "hook", "run", "post-checkout", "--", old, seed, "1", check=False
        )
        self.assertEqual(failed.returncode, 7, failed.stderr)
        self.assertTrue((sibling / ".codex/skills/default").is_symlink())

    def test_project_compatibility_real_hook_isolates_invoking_root_and_preserves_runtime(
        self,
    ):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        self.make_set(self.root, "personal")
        (self.root / ".skillset.lock").write_text("existing lock\n")
        (self.root / "operator-metadata").write_text("preserve\n")
        repo = self.new_repository()
        independent = self.sandbox / "independent"
        self.git(repo, "clone", str(repo), str(independent))
        independent_before = self.filesystem_snapshot(independent)
        runtime = self.filesystem_snapshot(self.root)
        ignore = [
            repo / ".gitignore",
            repo / ".git/info/exclude",
            self.home / ".gitignore",
        ]
        ignore[0].write_text("operator-ignore\n")
        ignore[2].write_text("global-ignore\n")
        self.git(repo, "config", "--local", "core.excludesFile", str(ignore[2]))
        ignored_before = {path: path.read_bytes() for path in ignore}
        enabled = self.project_operation("enable", "personal", repo)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        sibling = self._check_project_checkout_with_explicit_git_paths(repo)
        self.assertEqual(self.filesystem_snapshot(independent), independent_before)
        self.assertEqual(self.filesystem_snapshot(self.root), runtime)
        for path, contents in ignored_before.items():
            self.assertEqual(path.read_bytes(), contents)
        self._check_project_teardown_with_removed_source(repo, independent, sibling)
        for path, contents in ignored_before.items():
            self.assertEqual(path.read_bytes(), contents)

    def _check_project_teardown_with_removed_source(self, repo, independent, sibling):
        removed = self.run_cli_in_process(
            "remove", "personal", "--yes", cwd=independent
        )
        self.assertEqual(removed.returncode, 0, removed.stderr)
        registry = (repo / ".git/project-skillsets.json").read_bytes()
        listed = self.run_cli_in_process(
            "codex",
            "list",
            "--project",
            cwd=repo,
            extra_environment=self.git_environment(),
        )
        self.assertEqual(listed.returncode, 1, listed.stderr)
        self.assertIn("personal [invalid:", listed.stdout)
        self.assertEqual((repo / ".git/project-skillsets.json").read_bytes(), registry)
        disabled = self.project_operation("disable", "personal", repo)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertFalse(os.path.lexists(sibling / ".codex/skills/personal"))
        self.assertFalse((repo / ".git/project-skillsets.json").exists())

    def _check_project_checkout_with_explicit_git_paths(self, repo):
        sibling = self.sandbox / "linked"
        # Log the real Git hook environment independently of the named hook.
        log = self.sandbox / "git-environment.json"
        traditional = repo / ".git/hooks/post-checkout"
        traditional.write_text(
            f"#!{sys.executable}\nimport json,os\nfrom pathlib import Path\n"
            f"Path({str(log)!r}).write_text(json.dumps("
            "{k:v for k,v in os.environ.items() if k.startswith('GIT_')}))\n"
        )
        traditional.chmod(0o755)
        self.git(repo, "worktree", "add", "--detach", str(sibling))
        (repo / ".codex/skills/personal").unlink()
        (sibling / ".codex/skills/personal").unlink()
        admin = self.git(sibling, "rev-parse", "--absolute-git-dir").stdout.strip()
        self.git(
            sibling,
            f"--git-dir={admin}",
            f"--work-tree={sibling}",
            "checkout",
            "--detach",
            "HEAD",
        )
        exported = json.loads(log.read_text())
        self.assertEqual(exported.get("GIT_DIR"), admin)
        # Git normalizes the explicitly supplied worktree to the hook's cwd.
        self.assertEqual(exported.get("GIT_WORK_TREE"), ".")
        self.assertTrue((sibling / ".codex/skills/personal").is_symlink())
        self.assertFalse(os.path.lexists(repo / ".codex/skills/personal"))
        return sibling

    def test_project_compatibility_disable_removes_tracked_canonical_local_link(self):
        self.require_native_hooks()
        self.make_managed_layout(self.home)
        repo = self.new_repository()
        local = self.run_cli_in_process(
            "codex", "enable", "default", "--local", cwd=repo
        )
        self.assertEqual(local.returncode, 0, local.stderr)
        link = repo / ".codex/skills/default"
        self.git(repo, "add", ".codex/skills/default")
        self.git(repo, "commit", "-qm", "tracked canonical fixture")
        enabled = self.project_operation("enable", "default", repo)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        disabled = self.project_operation("disable", "default", repo)
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertFalse(os.path.lexists(link))
        self.assertIn(
            " D .codex/skills/default", self.git(repo, "status", "--porcelain").stdout
        )
