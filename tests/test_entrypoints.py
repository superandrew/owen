"""Public entry points: owen is the primary command, llm-dev is a compatibility alias.

Covers the checkout scripts, the installed-command declarations, the standalone build
and the GPU helper. All fixtures are local; no model, network or GPU is involved."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest

from llmdev import engine

ROOT = Path(__file__).resolve().parents[1]


def run(script, *args, env=None, timeout=20):
    return subprocess.run([str(script), *args], capture_output=True, text=True,
                          env=env, timeout=timeout)


class PublicCommandTests(unittest.TestCase):
    def test_checkout_has_owen_and_the_legacy_alias(self):
        for name in ("owen", "llm-dev", "gpu"):
            path = ROOT / "bin" / name
            self.assertTrue(path.is_file(), path)
            self.assertTrue(os.access(path, os.X_OK), f"{path} is not executable")

    def test_help_names_owen_and_documents_the_alias(self):
        out = run(ROOT / "bin/owen")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("usage: owen <command>", out.stdout)
        self.assertIn("Owen", out.stdout)
        self.assertIn("compatibility alias", out.stdout)
        self.assertNotIn("usage: llm-dev", out.stdout)

    def test_unknown_command_error_names_owen(self):
        out = run(ROOT / "bin/owen", "bogus-command")
        self.assertEqual(out.returncode, 2)
        self.assertIn("owen: unknown command 'bogus-command'", out.stderr)
        self.assertNotIn("llm-dev: unknown", out.stderr)

    def test_legacy_alias_returns_identical_json(self):
        contract_new = run(ROOT / "bin/owen", "contract")
        contract_old = run(ROOT / "bin/llm-dev", "contract")
        self.assertEqual(contract_new.returncode, 0, contract_new.stderr)
        self.assertEqual(contract_old.returncode, 0, contract_old.stderr)
        self.assertEqual(json.loads(contract_old.stdout), json.loads(contract_new.stdout))
        # Both entry points resolve the same active profile and see the same task store.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = dict(os.environ, LLMDEV_CONFIG_DIR=str(root),
                       LLMDEV_RESOURCE_LOCK=str(root / "resource.lock"))
            (root / "models.toml").write_text(
                '[models.one]\nbackend="mlx"\nmodel="/weights"\nctx=100\nport=8000\n')
            (root / "profiles.toml").write_text(
                'default="p"\ncatalog="models.toml"\n[profiles.p]\nmodel="one"\nharness="opencode"\n')
            state = root / "state"
            state.mkdir()
            for command in ("profiles", "list", "resource-status"):
                extra = ["--state", str(state)] if command == "list" else []
                new = run(ROOT / "bin/owen", *extra, command, env=env)
                old = run(ROOT / "bin/llm-dev", *extra, command, env=env)
                self.assertEqual(new.returncode, 0, new.stdout + new.stderr)
                self.assertEqual(old.returncode, 0, old.stdout + old.stderr)
                if command == "list":
                    self.assertEqual(old.stdout, new.stdout)
                else:
                    self.assertEqual(json.loads(old.stdout), json.loads(new.stdout), command)

    def test_install_metadata_exposes_owen_primary_with_alias(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text())
        self.assertEqual(data["project"]["name"], "owen")
        scripts = data["project"]["scripts"]
        self.assertEqual(scripts["owen"], "llmdev.cli:main")
        self.assertEqual(scripts["llm-dev"], "llmdev.cli:main")

    def test_worker_instructions_use_owen_and_keep_the_result_marker(self):
        prompt = engine.prompt_for({"goal": "A goal", "checks": ["true"]})
        self.assertIn("Owen", prompt)
        self.assertIn("LLMDEV_RESULT", prompt)  # response marker stays for compatibility
        self.assertNotIn("llm-dev", prompt)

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


class GpuHelperTests(unittest.TestCase):
    """bin/gpu execs the installed command; fake HOME fixtures prove selection and sharing."""

    def fake_home(self):
        home = Path(self.temp.name)
        bindir = home / ".local/bin"
        bindir.mkdir(parents=True)
        return home, bindir

    def stub(self, bindir, name):
        path = bindir / name
        path.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@"\n')
        path.chmod(0o755)
        return path

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home, self.bindir = self.fake_home()
        self.env = dict(os.environ, HOME=str(self.home), PATH=os.environ["PATH"])

    def test_prefers_owen_and_falls_back_to_legacy_llm_dev(self):
        self.stub(self.bindir, "llm-dev")
        out = run(ROOT / "bin/gpu", "status", env=self.env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.split(), ["resource-status"])
        out = run(ROOT / "bin/gpu", "run", "render", "--", "true", env=self.env)
        self.assertEqual(out.stdout.split(), ["resource", "--label", "render", "--", "true"])
        # Owen wins when both commands are installed; same engine, same queue.
        self.stub(self.bindir, "owen")
        out = run(ROOT / "bin/gpu", "run", "render", "--", "true", env=self.env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.split(), ["resource", "--label", "render", "--", "true"])

    def test_missing_installation_explains_how_to_install_owen(self):
        out = run(ROOT / "bin/gpu", "status", env=self.env)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("Install Owen", out.stderr)

    def test_usage_error_unchanged(self):
        self.stub(self.bindir, "owen")
        out = run(ROOT / "bin/gpu", "nonsense", env=self.env)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("gpu status | gpu run LABEL -- COMMAND", out.stderr)


if __name__ == "__main__":
    unittest.main()