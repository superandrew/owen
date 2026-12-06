import os
from pathlib import Path
import signal
import subprocess
import time

class Cancelled(Exception):
    pass

class Limited(Exception):
    pass


class TimedOut(Limited):
    pass


class ExplorationLimit(Limited):
    pass


def stop_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=3)
    except ProcessLookupError:
        pass


def execute(command, cwd, env, log, timeout, cancelled=lambda: False,
            max_log_bytes=20000000, *, watch=None):
    with Path(log).open("wb") as stream:
        proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=stream, stderr=subprocess.STDOUT,
                                start_new_session=True)
        started = time.monotonic()
        try:
            while proc.poll() is None:
                if cancelled():
                    raise Cancelled("Task cancelled")
                elapsed = time.monotonic() - started
                if elapsed > timeout:
                    raise TimedOut("Wall time budget exceeded")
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
