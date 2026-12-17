"""The worker-phase OS sandbox: what a confined command may and may not do.

Every test builds a small synthetic layout (a fake user home with credential stores, an Owen
state root and one task folder) and runs confined commands through the generated seatbelt
profile. No internet, no model and no GPU is involved: the only listener is a local one the
test itself starts, and the only non-local address is the reserved TEST-NET block, which the
sandbox refuses immediately instead of routing.
"""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from owen import engine, sandbox

SANDBOXED = sys.platform == "darwin" and Path(sandbox.SANDBOX_EXEC).is_file()
requires_sandbox = unittest.skipUnless(SANDBOXED, "the worker OS sandbox needs macOS sandbox-exec")

CONNECT = ("import socket, sys\n"
           "s = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=3)\n"
           "s.sendall(b'ping')\n"
           "print('CONNECTED', s.recv(4))\n"
           "s.close()\n")


@requires_sandbox
class SandboxLayout(unittest.TestCase):
    """A synthetic machine: fake home (denied), state root (readable) and one task folder."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        (self.home / ".ssh").mkdir(parents=True)
        (self.home / ".ssh" / "id_rsa").write_text("PRIVATE KEY MATERIAL")
        (self.home / ".netrc").write_text("machine secret login user password hunter2")
        (self.home / ".zshrc").write_text("echo planted\n")
        self.state = self.root / "state"
        self.folder = self.state / "tasks" / ("b" * 32)
        (self.folder / "workspace").mkdir(parents=True)
        self.text = sandbox.profile_text(task_folder=self.folder, state_root=self.state,
                                         real_home=self.home)

    def confined(self, *args, timeout=30, text=None):
        return subprocess.run([sandbox.SANDBOX_EXEC, "-p", text or self.text, *args],
                              capture_output=True, text=True, timeout=timeout)

    def sh(self, code, **kw):
        return self.confined("/bin/sh", "-c", code, **kw)


@requires_sandbox
class DeniedReadsTests(SandboxLayout):
    def test_credential_stores_in_the_home_are_unreadable(self):
        for path in (".ssh/id_rsa", ".netrc"):
            with self.subTest(path=path):
                r = self.sh(f"cat {self.home}/{path}")
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("Operation not permitted", r.stderr)

    def test_home_files_outside_the_task_are_unreadable(self):
        r = self.sh(f"cat {self.home}/.zshrc")
        self.assertNotEqual(r.returncode, 0)

    def test_the_state_root_stays_readable(self):
        r = self.sh(f"ls {self.state}/tasks && echo READABLE")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("READABLE", r.stdout)

    def test_the_task_workspace_stays_readable(self):
        (self.folder / "workspace" / "module.py").write_text("value = 1\n")
        r = self.sh(f"cat {self.folder}/workspace/module.py")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("value = 1", r.stdout)


@requires_sandbox
class DeniedWritesTests(SandboxLayout):
    def test_home_stays_unwritable(self):
        for target in (".zshrc", "planted.txt", ".ssh/authorized_keys"):
            with self.subTest(target=target):
                r = self.sh(f"echo x >> {self.home}/{target}")
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("Operation not permitted", r.stderr)
        self.assertFalse((self.home / "planted.txt").exists())
        self.assertFalse((self.home / ".ssh" / "authorized_keys").exists())

    def test_state_root_outside_the_task_folder_stays_unwritable(self):
        r = self.sh(f"echo x > {self.state}/planted")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.state / "planted").exists())

    def test_other_task_folders_stay_unwritable(self):
        other = self.state / "tasks" / ("c" * 32)
        other.mkdir()
        r = self.sh(f"echo x > {other}/planted")
        self.assertNotEqual(r.returncode, 0)

    def test_the_workspace_and_the_task_temp_dir_are_writable(self):
        r = self.sh(f"echo 'value = 2' > {self.folder}/workspace/module.py && "
                    f"mkdir -p {self.folder}/tmp && echo x > {self.folder}/tmp/f")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.folder / "workspace" / "module.py").read_text(), "value = 2\n")
        self.assertTrue((self.folder / "tmp" / "f").exists())

    def test_device_nodes_stay_writable(self):
        r = self.sh("echo x > /dev/null && echo DEVICE_OK")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("DEVICE_OK", r.stdout)

    def test_the_harness_scratch_area_is_writable_but_nothing_else_in_tmp(self):
        scratch = Path("/private/tmp/opencode/owen-sandbox-test")
        scratch.unlink(missing_ok=True)
        r = self.sh("mkdir -p /private/tmp/opencode && echo x > /private/tmp/opencode/owen-sandbox-test "
                    "&& echo SCRATCH_OK")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("SCRATCH_OK", r.stdout)
        try:
            self.assertTrue(scratch.exists())
        finally:
            scratch.unlink(missing_ok=True)
        r = self.sh("echo x > /private/tmp/owen-sandbox-elsewhere")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(Path("/private/tmp/owen-sandbox-elsewhere").exists())


@requires_sandbox
class NetworkTests(SandboxLayout):
    def listener(self, host):
        srv = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host, 0))
        srv.listen(4)
        self.addCleanup(srv.close)

        def serve():
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                with conn:
                    conn.recv(16)
                    conn.sendall(b"pong")
        threading.Thread(target=serve, daemon=True).start()
        return srv.getsockname()[1]

    def test_a_localhost_listener_is_reachable(self):
        port = self.listener("127.0.0.1")
        r = self.confined(sys.executable, "-c", CONNECT, "127.0.0.1", str(port))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("CONNECTED b'pong'", r.stdout)

    def test_the_loopback_ipv6_listener_is_reachable(self):
        port = self.listener("::1")
        r = self.confined(sys.executable, "-c", CONNECT, "::1", str(port))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("CONNECTED b'pong'", r.stdout)

    def test_a_loopback_listener_can_be_bound_inside_the_sandbox(self):
        code = ("import socket\n"
                "s = socket.socket()\n"
                "s.bind(('127.0.0.1', 0))\n"
                "s.listen(1)\n"
                "print('BOUND')\n")
        r = self.confined(sys.executable, "-c", code)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("BOUND", r.stdout)

    def test_non_local_addresses_are_refused(self):
        # 192.0.2.0/24 is reserved for documentation and never routed from a home machine:
        # the sandbox refuses the connect immediately, while a missing sandbox would instead
        # time out. Either way the confined command must not report a connection.
        for host in ("192.0.2.1", "198.51.100.1"):
            with self.subTest(host=host):
                r = self.confined(sys.executable, "-c", CONNECT, host, "9")
                self.assertNotEqual(r.returncode, 0)
                self.assertNotIn("CONNECTED", r.stdout)
                self.assertIn("Operation not permitted", r.stderr + r.stdout)

    def test_unix_sockets_inside_the_task_folder_are_allowed(self):
        # A short folder keeps the socket path under the AF_UNIX length limit.
        short = self.root / "u"; short.mkdir()
        text = sandbox.profile_text(task_folder=short, state_root=self.state, real_home=self.home)
        sock = short / "s"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock))
        srv.listen(1)
        self.addCleanup(srv.close)

        def serve():
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                conn.close()
        threading.Thread(target=serve, daemon=True).start()
        code = ("import socket, sys\n"
                "s = socket.socket(socket.AF_UNIX)\n"
                "s.connect(sys.argv[1])\n"
                "print('UNIX OK')\n")
        r = self.confined(sys.executable, "-c", code, str(sock), text=text)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("UNIX OK", r.stdout)

    def test_unix_sockets_outside_the_task_folder_are_refused(self):
        sock = self.state / "other.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock))
        srv.listen(1)
        self.addCleanup(srv.close)
        code = ("import socket, sys\n"
                "s = socket.socket(socket.AF_UNIX)\n"
                "s.connect(sys.argv[1])\n"
                "print('UNIX OK')\n")
        r = self.confined(sys.executable, "-c", code, str(sock))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Operation not permitted", r.stderr)


@requires_sandbox
class WrapTests(SandboxLayout):
    def test_wrap_runs_the_command_confined_and_probes_first(self):
        cmd = sandbox.wrap(["/bin/sh", "-c", f"echo hi > {self.folder}/workspace/out"],
                           folder=self.folder, state_root=self.state, home=self.home)
        self.assertEqual(cmd[:2], [sandbox.SANDBOX_EXEC, "-p"])
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.folder / "workspace" / "out").read_text().strip(), "hi")
        # The probe leaves nothing behind.
        self.assertFalse((self.state / sandbox.PROBE_NAME).exists())
        self.assertFalse((self.folder / sandbox.PROBE_NAME).exists())

    def test_wrap_refuses_when_the_platform_cannot_sandbox(self):
        with patch.object(sandbox, "supported", return_value=False):
            with self.assertRaises(sandbox.SandboxUnavailable):
                sandbox.wrap(["/bin/sh", "-c", "true"], folder=self.folder,
                             state_root=self.state, home=self.home)

    def test_describe_reports_the_isolation_truthfully(self):
        described = sandbox.describe()
        self.assertEqual(described["kind"], "os-sandbox")
        self.assertTrue(described["available"])
        with patch.object(sandbox, "supported", return_value=False):
            self.assertEqual(sandbox.describe()["kind"], "not-applied")
            self.assertFalse(sandbox.describe()["available"])


@requires_sandbox
class EngineIntegrationTests(unittest.TestCase):
    """The worker phase goes through the sandbox; an unavailable sandbox fails the task."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "source"; self.repo.mkdir()
        engine.git(self.repo, "init", "-q")
        (self.repo / "module.py").write_text("value = 1\n")
        (self.repo / "AGENTS.md").write_text("Project rules\n")
        engine.git(self.repo, "add", "--all")
        engine.git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-qm", "seed")
        self.state = self.root / "state"
        self.worker = self.root / "worker.py"
        self.worker.write_text(
            "import sys, os\nfrom pathlib import Path\n"
            "workspace = Path(sys.argv[1])\n"
            "(workspace / 'module.py').write_text('value = 2\\n')\n"
            "(workspace / 'env.txt').write_text(os.environ.get('TMPDIR', ''))\n"
            "print('OWEN_RESULT {\"summary\":\"fixture\",\"questions\":[]}')\n")
        self.profile = self.root / "profile.toml"
        self.profile.write_text('default="test"\n[profiles.test]\nmodel="fixture"\nharness="command"\n'
                                'external_url="http://127.0.0.1:1/v1"\ntimeout_s=30\ncommand='
                                + json.dumps([sys.executable, str(self.worker), "{workspace}"]) + "\n")
        self.env = patch.dict(os.environ, {"OWEN_QUEUE_LOCK": str(self.root / "queue.lock"),
                                           "OWEN_PROJECTS_DIR": str(self.root / "projects"),
                                           "OWEN_TRANSCRIPTS": str(self.root / "transcripts")})
        self.env.start(); self.addCleanup(self.env.stop)

    def submit(self):
        return engine.submit(self.repo, {"goal": "Change the value to two",
                                         "checks": ["python3 -B -c 'from module import value; assert value == 2'"]},
                             profile_file=self.profile, root=self.state, background=False)

    def test_the_worker_runs_confined_and_still_completes(self):
        task = self.submit()
        result = engine.work(task["id"], self.state)  # the real harnesses.run path, sandboxed
        self.assertEqual(result["status"], "awaiting_review", result.get("reason"))
        folder = engine.task_dir(task["id"], self.state)
        self.assertEqual((folder / "workspace" / "module.py").read_text(), "value = 2\n")
        # The worker's temp directory belongs to the task, inside the sandbox's writable folder.
        self.assertTrue(Path((folder / "workspace" / "env.txt").read_text()).is_relative_to(folder))

    def test_an_unavailable_sandbox_fails_the_task_instead_of_running_unconfined(self):
        task = self.submit()
        with patch.object(sandbox, "supported", return_value=False):
            result = engine.work(task["id"], self.state)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_code"], "sandbox_unavailable")
        self.assertIn("sandbox", result["reason"].lower())
        # Nothing ran: the workspace still holds the untouched clone.
        self.assertEqual((engine.task_dir(task["id"], self.state) / "workspace" / "module.py").read_text(),
                         "value = 1\n")

    def test_doctor_reports_the_os_sandbox(self):
        config_dir = self.root / "config"; config_dir.mkdir()
        (config_dir / "profiles.toml").write_text('default="test"\n[profiles.test]\nmodel="fixture"\n'
                                                  'harness="opencode"\nexternal_url="http://127.0.0.1:1/v1"\n')
        env = dict(os.environ, OWEN_CONFIG_DIR=str(config_dir),
                   PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        out = subprocess.run([sys.executable, "-B", "-m", "owen.cli", "doctor"],
                             capture_output=True, text=True, timeout=60, env=env, cwd=str(self.root))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        reported = json.loads(out.stdout)["isolation"]
        self.assertEqual(reported["kind"], "os-sandbox")
        self.assertTrue(reported["available"])


if __name__ == "__main__":
    unittest.main()