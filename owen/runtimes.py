"""Local model lifecycle and identity checks.

One managed model server serves every concurrent task with a compatible profile: the first
task starts it, the others join it, and each task holds an independent user lease (an OS
lock) for as long as it runs. The server belongs to none of the tasks: it is started in its
own session and an independent supervisor process stops it once its last user releases the
lease or dies, so a task ending or dying never takes the server down for the tasks still
using it, and the server is never left running with no users. Profiles with
manage_server = false keep using an external server exactly as before."""
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import config, store
from .registry import Model
from .server import build_command
from .process import Cancelled, TimedOut


def healthy(profile):
    try:
        with urllib.request.urlopen(profile["base_url"] + "/models", timeout=2) as r:
            ids = [row.get("id") for row in json.load(r).get("data", [])]
        return profile["model_spec"]["model"] in ids
    except (OSError, ValueError, KeyError):
        return False


def runtime_dir():
    """The shared home of managed servers; OWEN_RUNTIME_DIR can point tests elsewhere."""
    return Path(os.environ.get("OWEN_RUNTIME_DIR", config.state_root() / "shared-runtime"))


def _identity(profile):
    """A stable fingerprint of the configuration a managed server must serve."""
    spec = profile["model_spec"]
    payload = {"backend": spec.get("backend"), "model": spec.get("model"),
               "host": spec.get("host", ""), "port": spec.get("port"), "ctx": spec.get("ctx"),
               "args": list(spec.get("args", ())), "env": [list(x) for x in spec.get("env", ())]}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_state(directory):
    try:
        return store.read(directory / "state.json")
    except (FileNotFoundError, ValueError):
        return None


def _acquire(directory, cancel):
    """Take the lifecycle lock, checking cancellation while another task holds it."""
    while True:
        try:
            return store.lock(directory / "lifecycle.lock", nonblocking=True)
        except BlockingIOError:
            if cancel():
                raise Cancelled("Task cancelled while waiting for the shared model server")
            time.sleep(0.1)


def _stop(pid):
    """Stop a server process group; a managed server runs in its own session (pgid == pid)."""
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.05)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _ensure_supervisor(directory):
    """Start the supervisor that stops the server when its last user is gone, if none is live."""
    try:
        handle = store.lock(directory / "watchdog.lock", nonblocking=True)
    except BlockingIOError:
        return  # a supervisor already watches this server
    handle.close()
    env = os.environ.copy()
    env["PYTHONPATH"] = str(config.CODE_ROOT)
    subprocess.Popen([sys.executable, "-B", "-m", "owen.cli", "_runtime_watch", str(directory)],
                     env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


class ServerSession:
    """A task's hold on a shared managed server.

    release() detaches this task; the server keeps running for the tasks still using it. Its
    supervisor stops it only when no task holds a lease anymore. The hold never touches the
    queue slot: an ended or dead task gives its slot back by the queue's own rules."""

    def __init__(self, directory, pid, started, lease=None):
        self.directory = Path(directory)
        self.pid = pid
        self.started = started
        self._lease = lease

    @property
    def reused(self):
        """True when this task joined a server another task started."""
        return not self.started

    def release(self):
        """Detach this task; the supervisor stops the server once its last user is gone."""
        handle, self._lease = self._lease, None
        if handle is not None:
            handle.close()


def start(profile, folder, cancel):
    """Start or join this profile's managed model server.

    Concurrent tasks with a compatible profile share exactly one server; a later task joins a
    running one instead of restarting it. Returns None for command harnesses and for reused
    external servers (manage_server false); otherwise a ServerSession to release when the task
    ends. A server on the port that Owen did not start, or that Owen started for a different
    configuration, is refused with a clear error."""
    if profile["harness"] == "command":
        return None
    if not profile["manage_server"]:
        if healthy(profile):
            return None
        raise RuntimeError("The configured external model is not available")
    try:
        spec = dict(profile["model_spec"])
        spec["args"] = tuple(spec.get("args", ()))
        spec["env"] = tuple(tuple(x) for x in spec.get("env", ()))
        directory = runtime_dir() / str(spec["port"])
        identity = _identity(profile)
    except (KeyError, TypeError):
        # A profile without a usable server configuration keeps the plain endpoint checks.
        if healthy(profile):
            raise RuntimeError("The endpoint is already serving a model outside this task; use an explicitly unmanaged profile to reuse it without claiming known settings")
        raise RuntimeError("The configured external model is not available")
    # One lifecycle lock serialises starting, joining, restarting and the supervisor's stop,
    # so a task can never receive a server that is already shutting down.
    guard = _acquire(directory, cancel)
    try:
        state = _read_state(directory)
        serving = healthy(profile)
        alive = state is not None and _alive(state.get("pid", -1))
        if state is not None and state.get("identity") != identity:
            if serving or alive:
                raise RuntimeError("The port serves an Owen-managed server started for a different configuration; use an explicitly unmanaged profile to reuse it")
        elif serving and alive:
            return _join(profile, folder, directory, state, started=False)
        elif serving:
            # An occupied endpoint is never assumed to be the requested model.
            raise RuntimeError("The endpoint is already serving a model outside this task; use an explicitly unmanaged profile to reuse it without claiming known settings")
        elif alive:
            # The recorded server is still starting, in a task that may be gone: take over its
            # startup wait; if it cannot serve, stop it and restart it here.
            if _take_over(profile, cancel, state):
                return _join(profile, folder, directory, state, started=False)
            _stop(state["pid"])
        if state is not None:
            (directory / "state.json").unlink(missing_ok=True)
        _spawn(profile, cancel, directory, identity, spec)
        return _join(profile, folder, directory, _read_state(directory), started=True)
    finally:
        guard.close()


def _take_over(profile, cancel, state):
    """Wait for a server another task left starting; True once it serves the profile."""
    deadline = time.monotonic() + profile["startup_timeout_s"]
    while not healthy(profile):
        if cancel():
            raise Cancelled("Task cancelled during model startup")
        if not _alive(state.get("pid", -1)):
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)
    return True


def _spawn(profile, cancel, directory, identity, spec):
    cmd, extra = build_command(Model(**spec))
    env = os.environ.copy()
    env.update(extra)
    env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    stream = (directory / "server.log").open("ab")
    try:
        proc = subprocess.Popen(cmd, stdout=stream, stderr=subprocess.STDOUT,
                                start_new_session=True, env=env)
    finally:
        stream.close()
    store.atomic(directory / "state.json",
                 {"identity": identity, "port": spec["port"], "pid": proc.pid, "started_at": store.stamp()})
    deadline = time.monotonic() + profile["startup_timeout_s"]
    try:
        while not healthy(profile):
            if cancel():
                raise Cancelled("Task cancelled during model startup")
            if proc.poll() is not None:
                raise RuntimeError("Model server exited; see server.log")
            if time.monotonic() >= deadline:
                raise TimedOut("Model startup budget exceeded")
            time.sleep(0.2)
    except BaseException:
        _stop(proc.pid)
        (directory / "state.json").unlink(missing_ok=True)
        raise


def _join(profile, folder, directory, state, *, started):
    # One user lease per task, held as an OS lock for the task's lifetime: the supervisor
    # counts leases to decide when the server has no users left.
    lease = store.lock(directory / "users" / f"{Path(folder).name}.lock")
    _ensure_supervisor(directory)
    return ServerSession(directory, state["pid"], started, lease)


def supervise(directory, poll_s=0.5, grace_s=5.0):
    """Stop a managed server once no task uses it; runs as an independent Owen process.

    This supervisor deliberately shares no process with the tasks: it stops the server after
    the last user releases its lease or dies, and it never outlives the server. A short grace
    period lets a task arriving right after a departure join the running server instead of
    restarting it, while the server is still never left running with no users. All decisions
    happen under the lifecycle lock, so a task joining in the meantime is always seen."""
    directory = Path(directory)
    try:
        guard = store.lock(directory / "watchdog.lock", nonblocking=True)
    except BlockingIOError:
        return  # another supervisor already watches this server
    empty_since = None
    try:
        while True:
            time.sleep(poll_s)
            with store.lock(directory / "lifecycle.lock"):
                state = _read_state(directory)
                if state is None:
                    return
                for user in (directory / "users").glob("*.lock"):
                    try:
                        handle = store.lock(user, nonblocking=True)
                    except BlockingIOError:
                        continue  # a live task still holds this lease
                    handle.close()
                    user.unlink()  # its holder died; nothing keeps this lease alive
                if any((directory / "users").glob("*.lock")):
                    empty_since = None  # a task is served again; the stop is called off
                    continue
                now = time.monotonic()
                if empty_since is not None and now - empty_since >= grace_s:
                    _stop(state.get("pid", -1))
                    (directory / "state.json").unlink(missing_ok=True)
                    return
                if empty_since is None:
                    empty_since = now  # no users yet; the grace period starts counting
    finally:
        guard.close()


def observations(folder, profile):
    import re
    path = folder / "server.log"
    source = "task-owned Splash server.log"
    if not path.exists():
        # A shared managed server logs to its own directory, not to the task's folder.
        port = (profile.get("model_spec") or {}).get("port")
        shared = runtime_dir() / str(port) / "server.log" if port else None
        if shared is not None and shared.exists():
            path, source = shared, "shared Splash server.log"
    if profile["model_spec"]["backend"] != "splash" or not path.exists():
        return {"availability": "unavailable", "decode_tps": None, "ttft_s": None}
    text = path.read_text(errors="replace")
    matches = re.findall(r"Done .*?TTFT ([0-9.]+)s .*?([0-9.]+) tok/s", text)
    if not matches:
        return {"availability": "unavailable", "decode_tps": None, "ttft_s": None}
    requests = []
    for line in text.splitlines():
        if "Done" not in line:
            continue
        token = re.search(r"input ([0-9,]+).*?cached ([0-9,]+).*?output ([0-9,]+)", line)
        if token:
            requests.append({"prompt_tokens": int(token[1].replace(",", "")),
                             "cached_prompt_tokens": int(token[2].replace(",", "")),
                             "completion_tokens": int(token[3].replace(",", ""))})
    starts = len(re.findall(r"Started .*?request [0-9]+", text))
    totals = {k: sum(r[k] for r in requests) for k in ("prompt_tokens", "cached_prompt_tokens", "completion_tokens")}
    totals["uncached_prompt_tokens"] = totals["prompt_tokens"] - totals["cached_prompt_tokens"]
    return {"availability": "server_reported", "source": source,
            "requests": requests, "totals": totals,
            "request_coverage": {"started": starts, "finished_with_tokens": len(requests),
                                 "complete": starts > 0 and starts == len(requests)},
            "decode_tps": [float(rate) for ttft, rate in matches],
            "ttft_s": [float(ttft) for ttft, rate in matches],
            "note": "Native request observations, not the end-to-end software task speed or a cross-runtime quality comparison."}