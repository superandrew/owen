"""Public entry points: owen is the only command; the old llm-dev name is gone.

Covers the checkout scripts, the installed-command declarations and the standalone build. All fixtures are local; no model, network or GPU is involved."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest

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


if __name__ == "__main__":
    unittest.main()