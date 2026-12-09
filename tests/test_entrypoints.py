"""Public entry points: owen is the only command; the old llm-dev name is gone.

Covers the checkout scripts, the installed-command declarations and the standalone build. All fixtures are local; no model, network or GPU is involved."""
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from owen import engine

ROOT = Path(__file__).resolve().parents[1]


def run(script, *args, env=None, timeout=20):
    return subprocess.run([str(script), *args], capture_output=True, text=True,
                          env=env, timeout=timeout)


class PublicCommandTests(unittest.TestCase):
    def test_checkout_has_owen_only(self):
        for name in ("owen",):
            path = ROOT / "bin" / name
            self.assertTrue(path.is_file(), path)
            self.assertTrue(os.access(path, os.X_OK), f"{path} is not executable")
        self.assertFalse((ROOT / "bin/llm-dev").exists())
        self.assertFalse((ROOT / "bin/gpu").exists())

    def test_help_names_owen_only(self):
        out = run(ROOT / "bin/owen")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("usage: owen <command>", out.stdout)
        self.assertIn("Owen", out.stdout)
        self.assertNotIn("llm-dev", out.stdout.lower())

    def test_unknown_command_error_names_owen(self):
        out = run(ROOT / "bin/owen", "bogus-command")
        self.assertEqual(out.returncode, 2)
        self.assertIn("owen: unknown command 'bogus-command'", out.stderr)

    def test_owen_config_dir_is_honoured(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = dict(os.environ, OWEN_CONFIG_DIR=str(root), OWEN_QUEUE_LOCK=str(root / "queue.lock"))
            (root / "models.toml").write_text(
                '[models.one]\nbackend="mlx"\nmodel="/weights"\nctx=100\nport=8000\n')
            (root / "profiles.toml").write_text(
                'default="p"\ncatalog="models.toml"\n[profiles.p]\nmodel="one"\nharness="opencode"\n')
            out = run(ROOT / "bin/owen", "profiles", env=env)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            self.assertIn(str(root / "profiles.toml"), out.stdout)

    def test_install_metadata_exposes_only_owen(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text())
        self.assertEqual(data["project"]["name"], "owen")
        scripts = data["project"]["scripts"]
        self.assertEqual(scripts["owen"], "owen.cli:main")
        self.assertEqual(set(scripts), {"owen"})

    def test_worker_instructions_use_owen_and_keep_the_result_marker(self):
        prompt = engine.prompt_for({"goal": "A goal", "checks": ["true"]})
        self.assertIn("Owen", prompt)
        self.assertIn("OWEN_RESULT", prompt)
        self.assertNotIn("llm-dev", prompt)
        self.assertNotIn("LLMDEV", prompt)

    def test_standalone_build_defaults_to_owen_and_runs(self):
        self.assertIn('"dist/owen"', (ROOT / "tools/build.py").read_text())
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "owen-build"
            built = subprocess.run([sys.executable, "-B", str(ROOT / "tools/build.py"), str(target)],
                                   capture_output=True, text=True, timeout=60)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            self.assertTrue(target.is_file())
            help_out = subprocess.run([sys.executable, str(target)], capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(help_out.returncode, 0, help_out.stderr)
            self.assertIn("usage: owen <command>", help_out.stdout)
            contract = subprocess.run([sys.executable, str(target), "contract"], capture_output=True,
                                      text=True, timeout=30)
            self.assertEqual(contract.returncode, 0, contract.stderr)
            self.assertEqual(json.loads(contract.stdout)["schema"], 1)


class SubmitRequestFieldTests(unittest.TestCase):
    """The --goal/--acceptance/--context/--check form records the same request as the JSON file form."""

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
        self.profile = self.root / "profile.toml"
        self.profile.write_text('default="test"\n[profiles.test]\nmodel="fixture"\nharness="command"\nexternal_url="http://127.0.0.1:1/v1"\ncommand=["true"]\ntimeout_s=10\n')
        self.state = self.root / "state"
        env = patch.dict(os.environ, {"OWEN_QUEUE_LOCK": str(self.root / "queue.lock"),
                                      "OWEN_PROJECTS_DIR": str(self.root / "project-settings"),
                                      "OWEN_TRANSCRIPTS": str(self.root / "transcripts")})
        env.start(); self.addCleanup(env.stop)

    def tasks(self):
        folder = self.state / "tasks"
        return sorted(folder.iterdir()) if folder.is_dir() else []

    def submit(self, *args):
        """Call owen submit, recording the request but never launching a worker."""
        real = engine.submit
        def spy(repo, request, profile=None, profile_file=None, root=None, background=True, **kw):
            return real(repo, request, profile, profile_file, root, background=False)
        from owen import cli
        with patch("owen.engine.submit", side_effect=spy):
            code = cli.main(["--state", str(self.state), "submit", "--repo", str(self.repo),
                             "--profile-file", str(self.profile), *args])
        self.assertEqual(code, 0)

    def request_of(self, task):
        return json.loads((task / "request.json").read_text())

    def test_flag_form_records_the_same_request_as_the_json_file(self):
        request = {"goal": "Change the value to two",
                   "acceptance": "The module exports value == 2",
                   "context": "One module only",
                   "checks": ["python3 -B -c 'from module import value; assert value == 2'"]}
        json_file = self.root / "request.json"
        json_file.write_text(json.dumps(request))
        self.submit("--request", str(json_file))
        self.submit("--goal", request["goal"], "--acceptance", request["acceptance"],
                    "--context", request["context"], "--check", request["checks"][0])
        tasks = self.tasks()
        self.assertEqual(len(tasks), 2)
        expected = engine.validate(dict(request))
        self.assertEqual(self.request_of(tasks[0]), expected)
        self.assertEqual(self.request_of(tasks[1]), expected,
                         "the flag form must record the same request as the JSON file")

    def test_checks_may_be_given_several_times(self):
        self.submit("--goal", "A goal", "--check", "true", "--check", "false")
        self.assertEqual(self.request_of(self.tasks()[0])["checks"], ["true", "false"])

    def test_mixed_request_and_fields_fail_before_creating_a_task(self):
        json_file = self.root / "request.json"
        json_file.write_text(json.dumps({"goal": "A goal", "checks": ["true"]}))
        from owen import cli
        for extra in (["--goal", "Other"], ["--check", "true"], ["--acceptance", "x"], ["--context", "y"]):
            before = self.tasks()
            code = cli.main(["--state", str(self.state), "submit", "--repo", str(self.repo),
                             "--request", str(json_file), *extra])
            self.assertEqual(code, 2, extra)
            self.assertEqual(self.tasks(), before, f"{extra} created a task")

    def test_missing_fields_fail_before_creating_a_task(self):
        from owen import cli
        for args, expected in (([], "Supply the request"),
                               (["--acceptance", "x"], "nonempty goal"),
                               (["--goal", "A goal"], "checks"),
                               (["--goal", "   "], "nonempty goal")):
            before = self.tasks()
            out = StringIO()
            with patch("sys.stdout", out):
                code = cli.main(["--state", str(self.state), "submit", "--repo", str(self.repo), *args])
            self.assertEqual(code, 2, args)
            self.assertIn(expected, json.loads(out.getvalue())["error"])
            self.assertEqual(self.tasks(), before, f"{args} created a task")

    def test_request_file_missing_still_errors(self):
        from owen import cli
        out = StringIO()
        with patch("sys.stdout", out):
            code = cli.main(["--state", str(self.state), "submit", "--repo", str(self.repo),
                             "--request", str(self.root / "absent.json")])
        self.assertEqual(code, 2)
        self.assertEqual(self.tasks(), [])

    def test_submit_help_shows_one_copyable_example(self):
        out = run(ROOT / "bin/owen", "submit", "-h")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn('owen submit --repo . --goal "Fix the crash" --check "python3 -m pytest"', out.stdout)


if __name__ == "__main__":
    unittest.main()
