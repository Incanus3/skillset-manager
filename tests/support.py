import contextlib
import errno
import fcntl
import io
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
LIBRARY_ROOT = REPOSITORY_ROOT / "lib"
sys.path.insert(0, str(LIBRARY_ROOT))

from skillset import cli
from skillset.errors import OperationalError
from skillset.layout import validate_name

SKILLSET = REPOSITORY_ROOT / "bin" / "skillset"
EMPTY_LOCK = {"version": 3, "skills": {}, "dismissed": {}}


class SkillsetTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.sandbox = Path(self.temporary_directory.name)
        self.home = self.new_home("home")
        self.root = self.home / ".agents"

    def new_home(self, name):
        home = self.sandbox / name
        home.mkdir()
        return home

    def environment(self, home=None, extra=None):
        environment = os.environ.copy()
        environment["HOME"] = str(home or self.home)
        environment["USERPROFILE"] = str(home or self.home)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment.pop("XDG_STATE_HOME", None)
        environment.pop("PYTHONHOME", None)
        environment.pop("PYTHONPATH", None)
        if extra:
            environment.update(extra)
        return environment

    def git_environment(self, extra=None):
        env = self.environment(
            extra={
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_AUTHOR_NAME": "Skillset Test",
                "GIT_AUTHOR_EMAIL": "test@example.invalid",
                "GIT_COMMITTER_NAME": "Skillset Test",
                "GIT_COMMITTER_EMAIL": "test@example.invalid",
                "PATH": str(SKILLSET.parent) + os.pathsep + os.environ.get("PATH", ""),
            }
        )
        if extra:
            env.update(extra)
        return env

    def git(self, cwd, *args, check=True, extra=None):
        if shutil.which("git") is None:
            self.skipTest("Git is unavailable")
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            env=self.git_environment(extra),
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def new_repository(self, name="repo"):
        path = self.sandbox / name
        path.mkdir()
        self.git(path, "init", "-q")
        (path / "seed").write_text("seed\n")
        self.git(path, "add", "seed")
        self.git(path, "commit", "-qm", "seed")
        return path

    def project_operation(self, operation, name, cwd, *options):
        return self.run_cli_in_process(
            "codex",
            operation,
            name,
            "--project",
            *options,
            cwd=cwd,
            extra_environment=self.git_environment(),
        )

    def claude_project(self, cwd, *arguments):
        return self.run_cli_in_process(
            "claude",
            *arguments,
            "--project",
            cwd=cwd,
            extra_environment=self.git_environment(),
        )

    def new_claude_project_repo(self):
        self.require_native_hooks()
        self.initialize()
        return self.new_repository()

    def add_detached_worktree(self, repo, name, *, checkout=True):
        worktree = self.sandbox / name
        options = () if checkout else ("--no-checkout",)
        result = self.git(repo, "worktree", "add", "--detach", *options, str(worktree))
        return worktree, result

    def move_skillsets_to(self, destination):
        managed = self.root / "skillsets"
        managed.rename(destination)
        self.write_config(self.home, destination)
        managed.symlink_to(destination, target_is_directory=True)
        return destination

    def assert_cli_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def assert_claude_project_refused_without_changes(
        self,
        cwd,
        *arguments,
        diagnostic,
        snapshot_root=None,
    ):
        root = self.sandbox if snapshot_root is None else snapshot_root
        before = self.filesystem_snapshot(root)
        result = self.claude_project(cwd, *arguments)
        self.assert_refused(result)
        self.assertIn(str(diagnostic), result.stderr)
        self.assertEqual(self.filesystem_snapshot(root), before)

    @contextlib.contextmanager
    def git_version(self, version, extra=None):
        run = subprocess.run

        def run_with_version(command, *args, **kwargs):
            if command == ["git", "--version"]:
                return subprocess.CompletedProcess(command, 0, version.encode(), b"")
            return run(command, *args, **kwargs)

        with (
            mock.patch.dict(os.environ, self.git_environment(extra), clear=True),
            mock.patch("subprocess.run", side_effect=run_with_version),
        ):
            yield

    def require_native_hooks(self):
        result = self.git(self.home, "--version")
        version = re.search(r"git version (\d+)\.(\d+)", result.stdout)
        if not version or tuple(map(int, version.groups())) < (2, 54):
            self.skipTest("native config hooks require Git 2.54 or newer")

    def register_project_hook(self, repository, names=("default",)):
        from skillset import project

        with mock.patch.dict(os.environ, self.git_environment(), clear=True):
            context = project.discover(repository)
            project.write_names(context.common_dir, names)
            project.install_hook(context)
        return context

    def run_cli(
        self,
        *arguments,
        home=None,
        cwd=None,
        extra_environment=None,
        input_text=None,
        timeout=5,
    ):
        return subprocess.run(
            [str(SKILLSET), *arguments],
            cwd=cwd or home or self.home,
            env=self.environment(home, extra_environment),
            text=True,
            input=input_text,
            capture_output=True,
            timeout=timeout,
            check=False,
        )

    def run_cli_in_process(
        self,
        *arguments,
        home=None,
        cwd=None,
        extra_environment=None,
        input_text=None,
    ):
        original_environment = os.environ.copy()
        original_directory = os.getcwd()
        original_argv = sys.argv
        original_stdin = sys.stdin
        original_stdout = sys.stdout
        original_stderr = sys.stderr
        stdout = io.StringIO()
        stderr = io.StringIO()
        command = [str(SKILLSET), *arguments]
        environment = self.environment(home, extra_environment)
        try:
            os.environ.clear()
            os.environ.update(environment)
            os.chdir(cwd or home or self.home)
            sys.argv = ["skillset", *arguments]
            sys.stdin = io.StringIO(input_text if input_text is not None else "")
            sys.stdout = stdout
            sys.stderr = stderr
            return self._invoke_cli_in_process(command, stdout, stderr)
        finally:
            os.environ.clear()
            os.environ.update(original_environment)
            os.chdir(original_directory)
            sys.argv = original_argv
            sys.stdin = original_stdin
            sys.stdout = original_stdout
            sys.stderr = original_stderr

    def _invoke_cli_in_process(self, command, stdout, stderr):
        try:
            returncode = cli.main()
        except SystemExit as error:
            returncode = error.code
        return subprocess.CompletedProcess(
            command,
            returncode,
            stdout.getvalue(),
            stderr.getvalue(),
        )

    def run_import_probe(self, *arguments, home=None):
        probe = r"""
import contextlib
import io
import json
import os
import sys

before_cli = set(sys.modules)
from skillset import cli

command = json.loads(os.environ["SKILLSET_IMPORT_PROBE_ARGUMENTS"])
before = set(sys.modules)
stdout = io.StringIO()
stderr = io.StringIO()
with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
    try:
        sys.argv = ["skillset", *command]
        returncode = cli.main()
    except SystemExit as error:
        returncode = error.code
print(json.dumps({
    "returncode": returncode,
    "stdout": stdout.getvalue(),
    "stderr": stderr.getvalue(),
    "initial_modules": sorted(
        name
        for name in before - before_cli
        if name.startswith("skillset.")
    ),
    "loaded_modules": sorted(
        name
        for name in set(sys.modules) - before
        if name.startswith("skillset.")
    ),
}))
"""
        environment = self.environment(home)
        environment["PYTHONPATH"] = str(LIBRARY_ROOT)
        environment["SKILLSET_IMPORT_PROBE_ARGUMENTS"] = json.dumps(arguments)
        result = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=home or self.home,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def run_cli_tty(
        self, *arguments, cwd=None, extra_environment=None, terminal_columns=None
    ):
        environment = self.environment()
        environment.pop("NO_COLOR", None)
        environment["TERM"] = "xterm-256color"
        if extra_environment:
            environment.update(extra_environment)
        master, slave = os.openpty()
        if terminal_columns is not None:
            dimensions = struct.pack("HHHH", 24, terminal_columns, 0, 0)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, dimensions)
        process = subprocess.Popen(
            [str(SKILLSET), *arguments],
            cwd=cwd or self.home,
            env=environment,
            stdout=slave,
            stderr=subprocess.PIPE,
            text=False,
        )
        os.close(slave)
        try:
            chunks = self._read_pty_chunks(master)
            _stdout, stderr = process.communicate(timeout=5)
        finally:
            os.close(master)
            if process.poll() is None:
                process.kill()
                process.wait(timeout=2)
        stdout = b"".join(chunks).decode("utf-8").replace("\r\n", "\n")
        return subprocess.CompletedProcess(
            process.args, process.returncode, stdout, stderr.decode("utf-8")
        )

    def _read_pty_chunks(self, master):
        chunks = []
        while True:
            try:
                chunk = os.read(master, 4096)
            except OSError as error:
                if error.errno == errno.EIO:
                    break
                raise
            if not chunk:
                break
            chunks.append(chunk)
        return chunks

    def popen_cli(
        self,
        *arguments,
        home=None,
        extra_environment=None,
        start_new_session=False,
        stdin=None,
    ):
        return subprocess.Popen(
            [str(SKILLSET), *arguments],
            cwd=home or self.home,
            env=self.environment(home, extra_environment),
            text=True,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=start_new_session,
        )

    def write_lock(self, path, value=EMPTY_LOCK, *, raw=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        data = raw if raw is not None else json.dumps(value) + "\n"
        path.write_text(data, encoding="utf-8")

    def write_config(self, home, source, value=None, *, raw=None):
        root = home / ".agents"
        root.mkdir(parents=True, exist_ok=True)
        config = root / "config.json"
        data = (
            raw
            if raw is not None
            else json.dumps(
                value
                if value is not None
                else {"version": 1, "skillsets_directory": str(source)}
            )
            + "\n"
        )
        config.write_text(data, encoding="utf-8")
        return config

    def make_set(self, root, name, lock=EMPTY_LOCK):
        skillset = root / "skillsets" / name
        (skillset / "skills").mkdir(parents=True)
        self.write_lock(skillset / ".skill-lock.json", lock)
        return skillset

    def make_manual_set(self, root, name):
        skillset = root / "skillsets" / name
        (skillset / "skills").mkdir(parents=True)
        (skillset / ".skillset-manual").touch()
        return skillset

    def make_managed_layout(self, home, name="default"):
        root = home / ".agents"
        self.make_set(root, name)
        (root / "active").symlink_to(f"skillsets/{name}")
        (root / "skills").symlink_to("active/skills")
        (root / ".skill-lock.json").symlink_to("active/.skill-lock.json")
        return root

    def initialize(self, name="default", home=None):
        result = self.run_cli("init", name, home=home)
        self.assertEqual(result.returncode, 0, result.stderr)
        return (home or self.home) / ".agents"

    def assert_aliases(self, root, active):
        expected = {
            "active": f"skillsets/{active}",
            "skills": "active/skills",
            ".skill-lock.json": "active/.skill-lock.json",
        }
        for name, target in expected.items():
            path = root / name
            self.assertTrue(path.is_symlink(), path)
            self.assertEqual(os.readlink(path), target)

    def assert_empty_set(self, root, name):
        skillset = root / "skillsets" / name
        self.assertTrue(skillset.is_dir())
        self.assertFalse(skillset.is_symlink())
        self.assertEqual(list((skillset / "skills").iterdir()), [])
        self.assertEqual(
            json.loads((skillset / ".skill-lock.json").read_text(encoding="utf-8")),
            EMPTY_LOCK,
        )

    def write_skill(self, skills, directory, metadata, body=""):
        skill = skills / directory
        skill.mkdir()
        frontmatter = textwrap.dedent(metadata).strip("\n")
        skill.joinpath("SKILL.md").write_text(
            f"---\n{frontmatter}\n---\n{body}", encoding="utf-8"
        )
        return skill

    def filesystem_snapshot(self, root):
        snapshot = {}

        def visit(path, relative):
            metadata = path.lstat()
            kind = stat.S_IFMT(metadata.st_mode)
            payload = None
            if stat.S_ISLNK(metadata.st_mode):
                payload = os.readlink(path)
            elif stat.S_ISREG(metadata.st_mode):
                payload = path.read_bytes()
            snapshot[str(relative)] = (
                kind,
                stat.S_IMODE(metadata.st_mode),
                metadata.st_ino,
                metadata.st_size,
                metadata.st_mtime_ns,
                metadata.st_ctime_ns,
                payload,
            )
            if stat.S_ISDIR(metadata.st_mode):
                with os.scandir(path) as entries:
                    for entry in sorted(entries, key=lambda item: item.name):
                        visit(Path(entry.path), relative / entry.name)

        visit(root, Path("."))
        return snapshot

    def tree_contract_snapshot(self, root):
        return {
            relative: (metadata[0], metadata[1], metadata[3], metadata[6])
            for relative, metadata in self.filesystem_snapshot(root).items()
        }

    def fault_environment(self, source):
        directory = self.sandbox / f"fault-{len(list(self.sandbox.glob('fault-*')))}"
        directory.mkdir()
        (directory / "sitecustomize.py").write_text(
            textwrap.dedent(source), encoding="utf-8"
        )
        return {"PYTHONPATH": str(directory)}

    def fake_npx_environment(self, home=None):
        home = home or self.home
        directory = home / "fake-bin"
        directory.mkdir(exist_ok=True)
        executable = directory / "npx"
        executable.write_text(self._fake_npx_script(), encoding="utf-8")
        executable.chmod(0o755)
        record = home / "fake-npx-record.json"
        return {
            "PATH": str(directory) + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_NPX_RECORD": str(record),
        }, record

    def _fake_npx_script(self):
        return textwrap.dedent(
            """\
                #!/usr/bin/env python3
                import json
                import os
                import signal
                import sys
                import time
                from pathlib import Path

                def write_marker(variable, value=""):
                    path = os.environ.get(variable)
                    if path:
                        Path(path).write_text(str(value), encoding="utf-8")

                record = os.environ.get("FAKE_NPX_RECORD")
                if record:
                    Path(record).write_text(json.dumps({
                        "argv": sys.argv[1:],
                        "environment": {
                            "XDG_STATE_HOME_present": "XDG_STATE_HOME" in os.environ,
                            "XDG_STATE_HOME": os.environ.get("XDG_STATE_HOME"),
                        },
                        "pid": os.getpid(),
                    }), encoding="utf-8")

                def handle_signal(number, _frame):
                    write_marker("FAKE_NPX_SIGNAL", number)
                    raise SystemExit(int(os.environ.get("FAKE_NPX_SIGNAL_STATUS", "128")))

                signal.signal(signal.SIGINT, handle_signal)
                signal.signal(signal.SIGTERM, handle_signal)
                write_marker("FAKE_NPX_READY", os.getpid())
                if os.environ.get("FAKE_NPX_ECHO_STDIN"):
                    data = sys.stdin.read()
                    sys.stdout.write(data)
                    sys.stdout.flush()
                    sys.stderr.write(data)
                    sys.stderr.flush()
                wait_path = os.environ.get("FAKE_NPX_WAIT_FOR")
                while wait_path and not Path(wait_path).exists():
                    time.sleep(0.01)
                raise SystemExit(int(os.environ.get("FAKE_NPX_STATUS", "0")))
                """
        )

    def wait_for_path(self, path, process=None, timeout=5):
        deadline = time.monotonic() + timeout
        while not path.exists() and time.monotonic() < deadline:
            if process is not None and process.poll() is not None:
                self.fail(
                    f"process exited before creating {path}: {process.communicate()}"
                )
            time.sleep(0.01)
        self.assertTrue(path.exists(), f"timed out waiting for {path}")

    def wait_for_pid_exit(self, pid, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.01)
        self.fail(f"delegated child {pid} remained alive")

    def assert_fake_argv(self, record, expected):
        self.assertTrue(record.exists(), "fake npx was not invoked")
        payload = json.loads(record.read_text(encoding="utf-8"))
        self.assertEqual(payload["argv"], expected)
        return payload

    def assert_refused(self, result):
        self.assertEqual(result.returncode, 1, (result.stdout, result.stderr))

    def assert_invalid_name(self, name):
        with self.assertRaisesRegex(OperationalError, "invalid skillset name"):
            validate_name(name)

    def doctor_findings(self, result, severity):
        prefix = f"skillset: {severity}:"
        self.assertNotIn(prefix, result.stdout)
        for line in result.stderr.splitlines():
            if line:
                self.assertTrue(
                    line.startswith(("skillset: error:", "skillset: warning:")),
                    line,
                )
        return [line for line in result.stderr.splitlines() if line.startswith(prefix)]

    def assert_finding_line(self, lines, *fragments):
        lowered = [line.lower() for line in lines]
        expected = tuple(str(fragment).lower() for fragment in fragments)
        matches = [
            line for line in lowered if all(fragment in line for fragment in expected)
        ]
        self.assertEqual(len(matches), 1, (expected, lines))

    def assert_uninitialized_doctor_findings(self, result, root):
        errors = self.doctor_findings(result, "error")
        expected = (
            (root / ".skillset.lock", "lock", "missing"),
            (root / "skills", "alias", "missing"),
            (root / ".skill-lock.json", "alias", "missing"),
            (root / "active", "active", "missing"),
            (root / "skillsets", "skillsets", "missing"),
        )
        for fragments in expected:
            with self.subTest(finding=fragments):
                self.assert_finding_line(errors, *fragments)
        self.assertGreaterEqual(len(errors), len(expected))
        return errors

    def assert_no_doctor_findings(self, result):
        output = result.stdout + result.stderr
        self.assertNotIn("skillset: error:", output)
        self.assertNotIn("skillset: warning:", output)
