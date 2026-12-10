"""Shared managed-server checks: concurrent tasks with a compatible profile share exactly one
managed server. The first task starts it, the others join it; the server outlives the task
that started it, a task that dies during startup is restarted by a later task, and an
independent supervisor stops it once the last user releases or dies. A task that starts while
the last user is releasing gets a working server, never one that is shutting down. The shared
server never keeps the queue slot of a task that has ended or died.

Fixture server processes stand in for the model: each records its start, served requests and
stop in one file; no model is involved. Tasks that end or die run as separate processes,
never as threads."""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.request
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

# A stand-in model server (a fake backend binary): records start, requests and stop, and
# serves /models for the identity check and /generate as a real request. FIXTURE_SERVE=0
# makes it start without ever serving: a server stuck mid-startup.
SERVER = textwrap.dedent('''
    import json, os, signal, sys, time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    record = os.environ["FIXTURE_RECORD"]
    model = os.environ["FIXTURE_MODEL"]
    port = int(os.environ["FIXTURE_PORT"])
    delay = float(os.environ.get("FIXTURE_SERVE_DELAY", "0"))
    serve = os.environ.get("FIXTURE_SERVE", "1") == "1"

    def note(kind):
        fd = os.open(record, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            os.write(fd, (kind + "\\n").encode())
        finally:
            os.close(fd)

    def stopped(signum, frame):
        note("stop")
        os._exit(0)

    signal.signal(signal.SIGTERM, stopped)
    signal.signal(signal.SIGINT, stopped)
    note("start")
    if not serve:
        while True:
            time.sleep(0.05)
    time.sleep(delay)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/generate":
                note("request")
                body = b'{"ok": true}'
            else:
                body = json.dumps({"data": [{"id": model}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
''')

# A task process: starts (or joins) the shared server, makes one real request, reports whether
# it reused a server, then waits to be released. With mode "after-first" it proves it is still
# served after the first task has fully ended, then reports again.
TASK = textwrap.dedent('''
    import json, os, sys, time, urllib.request
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    from owen import runtimes

    repo, root, label, mode = sys.argv[1:5]
    root = Path(root)
    profile = json.loads((root / "profile.json").read_text())
    timeline = root / "timeline"
    folder = root / ("task-" + label)
    folder.mkdir(parents=True, exist_ok=True)
    cancel = lambda: (root / "cancel").exists()
    release = root / ("release-" + label)

    def note(state):
        with open(timeline, "a") as stream:
            stream.write(state + " " + label + "\\n")

    def request():
        url = profile["base_url"].replace("/v1", "") + "/generate"
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.status == 200

    session = runtimes.start(profile, folder, cancel)
    (root / (label + ".result.json")).write_text(json.dumps(
        {"reused": None if session is None else session.reused,
         "pid": None if session is None else session.pid}))
    request()
    note("ready")
    if mode == "after-first":
        deadline = time.monotonic() + 30
        while "done first" not in timeline.read_text():
            assert time.monotonic() < deadline, "first task never ended"
            time.sleep(0.05)
        request()
        note("served-after")
    deadline = time.monotonic() + 30
    while not release.exists():
        assert time.monotonic() < deadline, label
        time.sleep(0.03)
    if session is not None:
        session.release()
    note("done")
''')

# A task that also holds a queue slot, like a real worker: it records the slot's tracked
# children right after starting the shared server, then waits to be released or killed.
SLOT_TASK = textwrap.dedent('''
    import json, os, sys, time
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    from owen import queue, runtimes

    repo, root, label = sys.argv[1:4]
    root = Path(root)
    profile = json.loads((root / "profile.json").read_text())
    timeline = root / "timeline"
    folder = root / ("task-" + label)
    folder.mkdir(parents=True, exist_ok=True)
    handle = queue.acquire(Path(os.environ["OWEN_QUEUE_LOCK"]), label, False, lambda: False, 1)
    session = runtimes.start(profile, folder, lambda: False)
    entry = json.loads(Path(handle.path).read_text())
    (root / (label + ".result.json")).write_text(json.dumps({"children": entry.get("children", [])}))
    with open(timeline, "a") as stream:
        stream.write("ready " + label + "\\n")
    release = root / ("release-" + label)
    deadline = time.monotonic() + 30
    while not release.exists():
        assert time.monotonic() < deadline, label
        time.sleep(0.03)
    if session is not None:
        session.release()
    handle.close()
    with open(timeline, "a") as stream:
        stream.write("done " + label + "\\n")
''')


class SharedRuntimeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="owen-shared-runtime-")
        self.addCleanup(self._kill_supervisors)
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def _kill_supervisors(self):
        # Any supervisor left by a failed run exits on its own; this keeps test cleanup prompt.
        subprocess.run(["pkill", "-f", f"owen.cli _runtime_watch {self.base}"],
                       check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # --- scenario scaffolding -------------------------------------------------------------

    def free_port(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def scenario(self, name, serve="1", startup_timeout_s=15):
        """An isolated runtime directory, fake backend binary, profile and environment."""
        root = self.base / name
        bin_dir = root / "bin"
        bin_dir.mkdir(parents=True)
        shim = bin_dir / "ollama"
        shim.write_text(f"#!{sys.executable}\n" + SERVER)
        shim.chmod(0o755)
        port = self.free_port()
        env = dict(os.environ,
                   PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                   FIXTURE_RECORD=str(root / "record"),
                   FIXTURE_MODEL="fixture-model",
                   FIXTURE_PORT=str(port),
                   FIXTURE_SERVE=serve,
                   OWEN_RUNTIME_DIR=str(root / "runtime"),
                   OWEN_QUEUE_LOCK=str(root / "queue.lock"),
                   PYTHONPATH=str(ROOT))
        profile = self.profile(port)
        profile["startup_timeout_s"] = startup_timeout_s
        (root / "profile.json").write_text(json.dumps(profile))
        return root, env, profile

    def profile(self, port, model="fixture-model", manage=True):
        return {"harness": "opencode", "manage_server": manage,
                "model_spec": {"name": "fixture", "backend": "ollama", "model": model,
                               "ctx": 4096, "port": port},
                "base_url": f"http://127.0.0.1:{port}/v1"}

    def launch(self, root, env, label, mode="plain", script=TASK):
        log = (root / (label + ".log")).open("wb")
        self.addCleanup(log.close)
        return subprocess.Popen([sys.executable, "-B", "-c", script, str(ROOT), str(root), label, mode],
                                env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)

    def release(self, root, label):
        (root / ("release-" + label)).touch()

    # --- waiting and reading -------------------------------------------------------------

    def lines(self, root):
        path = root / "timeline"
        return path.read_text().splitlines() if path.exists() else []

    def records(self, root):
        path = root / "record"
        return path.read_text().splitlines() if path.exists() else []

    def wait_lines(self, root, expected, timeout=30):
        deadline = time.monotonic() + timeout
        lines = []
        while time.monotonic() < deadline:
            lines = self.lines(root)
            if all(line in lines for line in expected):
                return lines
            time.sleep(0.05)
        self.fail(f"timeline {expected!r} not reached, last: {lines!r}")

    def wait_count(self, root, kind, count, timeout=30):
        deadline = time.monotonic() + timeout
        rows = []
        while time.monotonic() < deadline:
            rows = self.records(root)
            if rows.count(kind) >= count:
                return rows
            time.sleep(0.05)
        self.fail(f"record {kind} x{count} not reached, last: {rows!r}")

    def wait_file(self, path, timeout=15):
        deadline = time.monotonic() + timeout
        while not path.exists():
            self.assertLess(time.monotonic(), deadline, str(path))
            time.sleep(0.03)

    def result(self, root, label):
        return json.loads((root / (label + ".result.json")).read_text())

    def state_path(self, root, profile):
        return root / "runtime" / str(profile["model_spec"]["port"]) / "state.json"

    # --- tests ---------------------------------------------------------------------------

    def test_two_tasks_share_one_server_until_the_last_one_ends(self):
        root, env, profile = self.scenario("share")
        first = self.launch(root, env, "first")
        second = self.launch(root, env, "second", mode="after-first")
        try:
            self.wait_lines(root, ["ready first", "ready second"])
            self.assertEqual(self.records(root).count("start"), 1,
                             "two tasks admitted together must share exactly one server")
            self.assertEqual(self.records(root).count("request"), 2)
            # Whichever task won the startup race owns the server; the other joined it.
            reused = [self.result(root, "first")["reused"], self.result(root, "second")["reused"]]
            self.assertEqual(reused.count(False), 1, "exactly one task started the server")
            self.assertEqual(reused.count(True), 1, "exactly one task joined it")
            # The first task ends; the second keeps being served afterwards.
            self.release(root, "first")
            self.wait_lines(root, ["done first", "served-after second"])
            self.assertNotIn("stop", self.records(root))
            self.release(root, "second")
            self.wait_lines(root, ["done second"])
            # The supervisor stops the server once the last user is gone.
            self.wait_count(root, "stop", 1)
            self.assertEqual(self.records(root).count("start"), 1)
        finally:
            for process in (first, second):
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    def test_a_task_that_dies_leaves_the_server_to_the_tasks_still_using_it(self):
        root, env, profile = self.scenario("death")
        first = self.launch(root, env, "first")
        procs = [first]
        try:
            self.wait_lines(root, ["ready first"])
            self.wait_count(root, "request", 1)
            # The task that started the server dies while a healthy server serves it.
            first.kill()
            first.wait(timeout=5)
            with urllib.request.urlopen(profile["base_url"] + "/models", timeout=2) as response:
                self.assertEqual(response.status, 200, "the server must outlive its starter")
            # Later tasks reuse that server instead of restarting it.
            for label in ("second", "third"):
                procs.append(self.launch(root, env, label))
                self.wait_lines(root, [f"ready {label}"])
                self.assertTrue(self.result(root, label)["reused"])
                self.assertEqual(self.records(root).count("start"), 1)
            # When the last user ends, the server is stopped: never left running with no users.
            for label in ("second", "third"):
                self.release(root, label)
            self.wait_lines(root, ["done second", "done third"])
            self.wait_count(root, "stop", 1)
            self.assertEqual(self.records(root).count("start"), 1)
        finally:
            for process in procs:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    def test_a_task_that_dies_during_startup_is_restarted_by_a_later_task(self):
        # A server that starts but never serves: its task is killed mid-startup.
        root, env, profile = self.scenario("stuck-startup", serve="0", startup_timeout_s=15)
        first = self.launch(root, env, "first")
        procs = [first]
        try:
            self.wait_file(self.state_path(root, profile))
            self.wait_count(root, "start", 1)
            first.kill()
            first.wait(timeout=5)
            # A later task takes over: it waits briefly, finds the server cannot serve,
            # stops it and restarts it.
            (root / "profile.json").write_text(json.dumps(dict(profile, startup_timeout_s=2)))
            live = dict(env, FIXTURE_SERVE="1")
            procs.append(self.launch(root, live, "second"))
            self.wait_lines(root, ["ready second"])
            self.assertFalse(self.result(root, "second")["reused"], "the later task restarts it")
            self.assertEqual(self.records(root).count("start"), 2)
            self.wait_count(root, "stop", 1, timeout=10)  # the wedged server was stopped
            self.release(root, "second")
            self.wait_lines(root, ["done second"])
            self.wait_count(root, "stop", 2)
        finally:
            for process in procs:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    def test_endpoints_owen_did_not_start_or_other_configurations_are_refused(self):
        root, env, profile = self.scenario("refusal")
        shim = root / "bin" / "ollama"
        external = subprocess.Popen([str(shim)], env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: external.poll() is None and external.kill())
        try:
            deadline = time.monotonic() + 15
            while True:
                try:
                    with urllib.request.urlopen(profile["base_url"] + "/models", timeout=2):
                        break
                except OSError:
                    self.assertLess(time.monotonic(), deadline, "fixture server never came up")
                    time.sleep(0.05)
            folder = root / "task-inline"
            folder.mkdir()
            with patch.dict(os.environ, env):
                from owen import runtimes
                # An endpoint on the port that Owen did not start is refused with a clear error,
                # and stays reusable only by an explicitly unmanaged profile.
                with self.assertRaisesRegex(RuntimeError, "already serving a model outside this task"):
                    runtimes.start(profile, folder, lambda: False)
                self.assertIsNone(runtimes.start(self.profile(profile["model_spec"]["port"], manage=False),
                                                 folder, lambda: False))
                self.assertFalse(self.state_path(root, profile).exists(),
                                 "a refused external endpoint leaves no managed state behind")
                external.kill()
                external.wait(timeout=5)
                deadline = time.monotonic() + 10
                while True:
                    try:
                        urllib.request.urlopen(profile["base_url"] + "/models", timeout=2)
                    except OSError:
                        break
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                # Once the port is free, Owen starts and shares its own server ...
                session = runtimes.start(profile, folder, lambda: False)
                self.assertFalse(session.reused)
                # ... and a profile for a different configuration is refused with a clear error.
                with self.assertRaisesRegex(RuntimeError, "different configuration"):
                    runtimes.start(self.profile(profile["model_spec"]["port"], model="other-model"),
                                   folder, lambda: False)
                session.release()
                self.wait_count(root, "stop", 1)
        finally:
            if external.poll() is None:
                external.kill()
                external.wait(timeout=5)

    def test_shared_server_never_holds_a_queue_slot(self):
        root, env, profile = self.scenario("slot")
        first = self.launch(root, env, "first", script=SLOT_TASK)
        try:
            self.wait_lines(root, ["ready first"])
            self.assertEqual(self.result(root, "first")["children"], [],
                             "the shared server must not be tracked in the task's slot")
            # The task dies while using the server: its slot is freed by the queue's rules
            # even though the server keeps running for a moment.
            first.kill()
            first.wait(timeout=5)
            with patch.dict(os.environ, env):
                from owen import queue
                handle = queue.acquire(Path(env["OWEN_QUEUE_LOCK"]), "next", False, lambda: False, 1)
                handle.close()
            # No users remain, so the supervisor stops the server: never running with no users.
            self.wait_count(root, "stop", 1)
        finally:
            if first.poll() is None:
                first.kill()
                first.wait(timeout=5)

    def test_a_task_starting_while_the_last_user_releases_gets_a_working_server(self):
        # Repeat because the arrival inside the release window is a race: whichever order the
        # two take, the joining task must get a working server, and the endpoint must end up
        # stopped once no task uses it.
        for index in (1, 2):
            with self.subTest(iteration=index):
                root, env, profile = self.scenario(f"race-{index}")
                first = self.launch(root, env, "first")
                second = None
                try:
                    self.wait_lines(root, ["ready first"])
                    self.release(root, "first")
                    # Started at the same moment the last user releases: the lifecycle lock
                    # means it either joins before the stop or starts a fresh server after.
                    second = self.launch(root, env, "second")
                    self.wait_lines(root, ["ready second"])
                    self.assertIn(self.records(root).count("start"), (1, 2))
                    self.release(root, "second")
                    self.wait_lines(root, ["done first", "done second"])
                    self.wait_count(root, "stop", self.records(root).count("start"))
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        try:
                            urllib.request.urlopen(profile["base_url"] + "/models", timeout=2)
                        except OSError:
                            break  # the port is free again: no server was left behind
                        time.sleep(0.05)
                    else:
                        self.fail("the server kept the port with no users left")
                finally:
                    for process in (first, second):
                        if process is not None and process.poll() is None:
                            process.kill()
                            process.wait(timeout=5)


class SharedMetricsScopingTests(unittest.TestCase):
    """A task's native_metrics on the shared server.log count only its own requests.

    Fixture logs stand in for the Splash server log: no model, server process or network.
    The task spans are recorded exactly as the shared-server lifecycle does: a span opens
    when the task joins, closes when it releases, and spans left by tasks whose leases are
    gone close when the next task joins."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="owen-metrics-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        environ = patch.dict(os.environ, {"OWEN_RUNTIME_DIR": str(self.base / "runtime")})
        environ.start()
        self.addCleanup(environ.stop)
        self.runtime = Path(os.environ["OWEN_RUNTIME_DIR"]) / "9999"
        self.runtime.mkdir(parents=True)
        self.log = self.runtime / "server.log"
        from owen import runtimes
        self.runtimes = runtimes
        self.profile = {"model_spec": {"backend": "splash", "port": 9999}}

    # --- fixture log scaffolding -----------------------------------------------------------

    def append(self, count, prompt=1000, cached=400, out=20):
        """Log `count` finished Splash requests, each with its start line."""
        with self.log.open("a") as stream:
            for n in range(1, count + 1):
                stream.write(f"Started · request {n}\n")
                stream.write(f"Done · request {n} · input {prompt:,} · cached {cached:,} "
                             f"· output {out} · TTFT 0.9s · 128.0 tok/s\n")

    def join(self, label):
        """A task's folder joining the shared server: its span opens at the current offset."""
        folder = self.base / ("task-" + label)
        folder.mkdir()
        self.runtimes._mark_usage(self.runtime, folder)
        return folder

    def leave(self, folder):
        self.runtimes._close_span(self.runtime, self.runtimes._usage_path(self.runtime, folder))

    def observe(self, folder):
        return self.runtimes.observations(folder, self.profile)

    # --- tests ------------------------------------------------------------------------------

    def test_a_solo_task_on_the_shared_server_keeps_complete_metrics(self):
        earlier = self.join("earlier")
        self.append(2)
        self.leave(earlier)
        mine = self.join("mine")
        self.append(3)
        self.leave(mine)
        obs = self.observe(mine)
        self.assertEqual(obs["availability"], "server_reported")
        self.assertIn("exclusive spans", obs["source"])
        # Only this task's three requests, never the two logged before it joined.
        self.assertEqual(len(obs["requests"]), 3)
        self.assertEqual(obs["totals"], {"prompt_tokens": 3000, "cached_prompt_tokens": 1200,
                                         "completion_tokens": 60, "uncached_prompt_tokens": 1800})
        self.assertTrue(obs["request_coverage"]["complete"])
        self.assertEqual(obs["decode_tps"], [128.0, 128.0, 128.0])
        self.assertEqual(obs["ttft_s"], [0.9, 0.9, 0.9])
        # The earlier task keeps its own two requests.
        self.assertEqual(len(self.observe(earlier)["requests"]), 2)

    def test_concurrent_tasks_get_ambiguous_metrics_instead_of_mixed_totals(self):
        first = self.join("first")
        self.append(1)
        second = self.join("second")  # first is still running: the tasks overlap
        self.append(2)
        self.leave(second)
        for folder, other in ((first, "task-second"), (second, "task-first")):
            obs = self.observe(folder)
            self.assertEqual(obs["availability"], "ambiguous")
            self.assertIn(other, obs["concurrent_tasks"])
            self.assertTrue(obs["note"])
            # No totals are presented as the task's own.
            self.assertNotIn("totals", obs)
            self.assertNotIn("requests", obs)
            self.assertIsNone(obs["decode_tps"])
            self.assertIsNone(obs["ttft_s"])

    def test_a_task_that_ran_alone_after_another_ended_keeps_full_metrics(self):
        first = self.join("first")
        self.append(2)
        self.leave(first)
        second = self.join("second")
        self.append(1, prompt=500, cached=100, out=50)
        self.leave(second)
        obs = self.observe(second)
        self.assertEqual(obs["availability"], "server_reported")
        self.assertEqual(obs["totals"], {"prompt_tokens": 500, "cached_prompt_tokens": 100,
                                         "completion_tokens": 50, "uncached_prompt_tokens": 400})
        self.assertEqual(len(self.observe(first)["requests"]), 2)

    def test_a_task_that_died_before_another_joined_does_not_contaminate_it(self):
        dead = self.join("dead")
        self.append(2)
        # The task dies: no release, its span stays open. The next join closes departed spans.
        self.runtimes._close_departed(self.runtime)
        later = self.join("later")
        self.append(1)
        self.leave(later)
        obs = self.observe(later)
        self.assertEqual(obs["availability"], "server_reported")
        self.assertEqual(len(obs["requests"]), 1)
        # The dead task's span closed where the log stood when it departed: its own requests only.
        self.assertEqual(len(self.observe(dead)["requests"]), 2)

    def test_a_running_task_sees_its_own_live_requests(self):
        mine = self.join("live")
        self.append(2)
        obs = self.observe(mine)  # the task has not released yet
        self.assertEqual(obs["availability"], "server_reported")
        self.assertEqual(len(obs["requests"]), 2)

    def test_a_shared_log_without_a_recorded_span_is_unavailable(self):
        self.append(2)
        mine = self.base / "task-norecord"
        mine.mkdir()
        obs = self.observe(mine)
        self.assertEqual(obs["availability"], "unavailable")
        self.assertIsNone(obs["decode_tps"])
        self.assertTrue(obs["note"])

    def test_a_task_owned_log_still_wins_over_the_shared_one(self):
        folder = self.base / "task-owned"
        folder.mkdir()
        folder.joinpath("server.log").write_text(
            "Started · request 1\nDone · request 1 · input 10 · cached 2 · output 3 · TTFT 0.5s · 64.0 tok/s\n")
        self.join("shared-other")
        self.append(5)
        obs = self.observe(folder)
        self.assertEqual(obs["availability"], "server_reported")
        self.assertEqual(obs["source"], "task-owned Splash server.log")
        self.assertEqual(obs["decode_tps"], [64.0])

    def test_a_truncated_shared_log_cannot_be_attributed(self):
        mine = self.join("mine")
        self.append(2)
        self.leave(mine)
        self.log.write_text("Started · request 1\n")  # the recorded span no longer fits
        obs = self.observe(mine)
        self.assertEqual(obs["availability"], "unavailable")
        self.assertIsNone(obs["decode_tps"])
        self.assertTrue(obs["note"])


if __name__ == "__main__":
    unittest.main()