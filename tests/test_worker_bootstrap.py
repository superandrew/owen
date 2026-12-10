"""The background worker always runs the Owen build that launched it.

`python -m owen.cli` puts the child's working directory first on sys.path, so a folder with
its own owen package (the Owen repository itself, or a decoy) used to shadow the installed
release: the worker then ran the wrong engine, profile, queue limit and state folders. These
tests reproduce that case with a decoy owen package in the working directory and pin every
`python -m owen.cli` child (the task worker and the runtime supervisor) to the launching
build. All fixtures are local; no model, network or GPU is involved."""
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from owen import config, engine, runtimes, store

ROOT = Path(__file__).resolve().parents[1]
TASK_ID = "a" * 32

DECOY_CLI = ('import os\nimport sys\nfrom pathlib import Path\n'
             'marker = os.environ.get("OWEN_TEST_DECOY_MARKER")\n'
             'if marker:\n'
             '    Path(marker).write_text("decoy cli ran with: " + " ".join(sys.argv))\n'
             'print("DECOY OWEN CLI WAS IMPORTED", file=sys.stderr)\n'
             'sys.exit(0)\n')

# A worker fixture that edits the module and reports; copied from the run-verdict tests.
WORKER = ('import sys\nfrom pathlib import Path\n'
          'Path(sys.argv[1], "module.py").write_text("value = 2\\n")\n'
          'print(\'OWEN_RESULT {"summary":"Changed the value","questions":[]}\')\n')


def make_decoy(root):
    """A working directory whose owen package would shadow the launching build."""
    decoy = root / "elsewhere"
    package = decoy / "owen"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("# decoy package: must never be imported by a worker\n")
    (package / "cli.py").write_text(DECOY_CLI)
    return decoy


def probe_build(command_prefix, env, decoy):
    """Run the captured interpreter flags from the decoy directory and report the owen the
    child imports: it must be the launching build, never the decoy."""
    out = subprocess.run([*command_prefix, "-c", "import owen; print(owen.__file__)"],
                         cwd=decoy, env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


class PinnedChildTests(unittest.TestCase):
    def test_pinned_child_ignores_owen_package_in_its_working_directory(self):
        from owen.process import child_python, pinned_env
        with tempfile.TemporaryDirectory() as temp:
            decoy = make_decoy(Path(temp))
            out = subprocess.run(child_python("-c", "import owen; print(owen.__file__)"),
                                 cwd=decoy, env=pinned_env(config.CODE_ROOT),
                                 capture_output=True, text=True, timeout=30)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(out.stdout.strip(), str(config.CODE_ROOT / "owen" / "__init__.py"))


class LaunchSiteTests(unittest.TestCase):
    """Both `python -m owen.cli` launch sites keep the guarantee, checked behaviorally with
    the interpreter flags and environment they actually pass."""

    def test_worker_launch_runs_the_launching_build(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            decoy = make_decoy(root)
            folder = root / "task"
            folder.mkdir()
            store.atomic(folder / "task.json", {"id": TASK_ID, "status": "queued", "finalized": False})
            with patch.dict(os.environ, {"OWEN_QUEUE_LOCK": str(root / "queue.lock")}), \
                    patch("subprocess.Popen") as popen:
                popen.return_value.pid = 4242
                engine._dispatch(folder, TASK_ID, root, False, background=True,
                                 enqueue=False, locked=False)
            args, kwargs = popen.call_args
            command, env = args[0], kwargs["env"]
            module = command.index("-m")
            self.assertEqual(command[module:module + 2], ["-m", "owen.cli"])
            self.assertEqual(env.get("PYTHONPATH"), str(config.CODE_ROOT))
            self.assertEqual(kwargs.get("cwd"), str(folder),
                             "the worker's working directory must not be a source tree")
            self.assertEqual(probe_build(command[:module], env, decoy),
                             str(config.CODE_ROOT / "owen" / "__init__.py"))

    def test_runtime_watch_launch_runs_the_launching_build(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            decoy = make_decoy(root)
            directory = root / "server"
            directory.mkdir()
            with patch("subprocess.Popen") as popen:
                runtimes._ensure_supervisor(directory)
            popen.assert_called_once()
            args, kwargs = popen.call_args
            command, env = args[0], kwargs["env"]
            module = command.index("-m")
            self.assertEqual(command[module:module + 2], ["-m", "owen.cli"])
            self.assertEqual(env.get("PYTHONPATH"), str(config.CODE_ROOT))
            self.assertEqual(kwargs.get("cwd"), str(directory))
            self.assertEqual(probe_build(command[:module], env, decoy),
                             str(config.CODE_ROOT / "owen" / "__init__.py"))


class DecoyWorkingDirectorySubmitTests(unittest.TestCase):
    """End to end: owen submit from a directory that contains an owen package still runs the
    worker on the launching build; the decoy is never imported and the task completes."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "source"; self.repo.mkdir()
        engine.git(self.repo, "init", "-q")
        (self.repo / "module.py").write_text("value = 1\n")
        (self.repo / "AGENTS.md").write_text("Project rules\n")
        engine.git(self.repo, "add", "--all")
        engine.git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-qm", "seed")
        self.state = self.root / "state"
        worker = self.root / "worker.py"
        worker.write_text(WORKER)
        self.profile = self.root / "profile.toml"
        self.profile.write_text('default="test"\n[profiles.test]\nmodel="fixture"\nharness="command"\n'
                                'external_url="http://127.0.0.1:1/v1"\ntimeout_s=10\ncommand='
                                + json.dumps([sys.executable, str(worker), "{workspace}"]) + "\n")
        self.marker = self.root / "decoy-ran.txt"
        self.decoy = make_decoy(self.root)
        self.env = dict(os.environ, OWEN_QUEUE_LOCK=str(self.root / "queue.lock"),
                        OWEN_PROJECTS_DIR=str(self.root / "project-settings"),
                        OWEN_TRANSCRIPTS=str(self.root / "transcripts"),
                        OWEN_TEST_DECOY_MARKER=str(self.marker))

    def test_submit_from_decoy_directory_runs_the_launching_build(self):
        out = subprocess.run([str(ROOT / "bin/owen"), "--state", str(self.state), "submit",
                              "--repo", str(self.repo), "--profile-file", str(self.profile),
                              "--goal", "Change the value to two",
                              "--check", "python3 -B -c 'from module import value; assert value == 2'"],
                             cwd=self.decoy, env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        task_id = json.loads(out.stdout)["id"]
        task_json = self.state / "tasks" / task_id / "task.json"
        # The decoy, if it runs at all, runs for a moment before exiting; wait briefly for it
        # so the reproduction fails fast, then wait for the real task to reach a verdict.
        deadline = time.monotonic() + 90
        if not self.marker.exists():
            while time.monotonic() < deadline:
                status = json.loads(task_json.read_text()).get("status")
                if status in engine.TERMINAL:
                    break
                if self.marker.exists():
                    break
                time.sleep(0.25)
        message = "the worker imported the decoy owen package from the working directory"
        if self.marker.exists():
            message += ": " + self.marker.read_text()
        self.assertFalse(self.marker.exists(), message)
        final = json.loads(task_json.read_text())
        self.assertEqual(final["status"], "awaiting_review", final.get("reason"))
        workspace = Path(final["artifacts"]["workspace"])
        self.assertEqual((workspace / "module.py").read_text(), "value = 2\n")


if __name__ == "__main__":
    unittest.main()