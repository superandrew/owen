import os
from pathlib import Path
import signal
import subprocess
import sys
import time

class Cancelled(Exception):
    pass

class Limited(Exception):
    pass


def child_python(*args):
    """Interpreter argv for an Owen child process that must run the launching build.

    -P keeps the child's working directory out of sys.path, so an owen package inside
    that directory (the Owen repository itself or any folder with its own owen package)
    can never shadow the build that launched it. Pair it with pinned_env()."""
    return [sys.executable, "-B", "-P", *args]


def pinned_env(code_root):
    """Environment for an Owen child process: PYTHONPATH pins the launcher's code root.

    Together with child_python() the child imports exactly the owen package the launcher
    imported, so it resolves the same production profile, state folders and queue."""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(code_root)
    return env


class TimedOut(Limited):
    pass


class ExplorationLimit(Limited):
    pass


class StopRequested(Limited):
    """The supervisor asked for a checkpoint; the worker stopped at a safe boundary."""


def stop_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    # The leader can exit before a child that ignores SIGTERM.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=3)


def execute(command, cwd, env, log, timeout, cancelled=lambda: False,
            max_log_bytes=20000000, *, watch=None, stop_requested=None, at_boundary=None, grace=0,
            lease=None):
    """Run command; stop on cancel at once, on budget or request at a safe boundary.

    With at_boundary, a budget or requested stop waits until at_boundary() is true (the
    worker finished a step) for at most grace seconds, so work in progress is not cut.
    With lease (the path of a queue slot), the child is recorded in the lease while it runs,
    so a dead slot holder keeps its slot until the child exits or is stopped.
    """
    if lease is not None:
        from . import queue
    with Path(log).open("wb") as stream:
        proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=stream, stderr=subprocess.STDOUT,
                                start_new_session=True)
        if lease is not None:
            queue.track(lease, proc.pid)
        started = time.monotonic()
        pending = None
        try:
            while proc.poll() is None:
                if cancelled():
                    raise Cancelled("Task cancelled")
                elapsed = time.monotonic() - started
                if pending is None:
                    if elapsed > timeout:
                        pending = (TimedOut("Wall time budget exceeded"), elapsed)
                    elif stop_requested is not None and stop_requested():
                        pending = (StopRequested("Checkpoint requested"), elapsed)
                if pending is not None:
                    exc, since = pending
                    if at_boundary is None or elapsed - since > grace:
                        raise exc
                    if at_boundary():
                        raise exc
                if stream.tell() > max_log_bytes:
                    raise Limited("Log size budget exceeded")
                if watch is not None:
                    watch(elapsed)
                time.sleep(0.05)
            if stream.tell() > max_log_bytes:
                raise Limited("Log size budget exceeded")
            return proc.returncode
        finally:
            stop_group(proc)
            if lease is not None:
                queue.untrack(lease, proc.pid)
