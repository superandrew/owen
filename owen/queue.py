"""Owen runs one task at a time (one local model): order waiting tasks and hold the slot lock."""
import os
import time
from pathlib import Path

from . import config, store
from .process import Cancelled


def slot():
    """The lock that lets one task run at a time; OWEN_QUEUE_LOCK can point tests elsewhere."""
    return Path(os.environ.get("OWEN_QUEUE_LOCK", config.ROOT / "state/queue.lock"))


def _directory(slot):
    return slot.with_name(f"{slot.name}.queue")


def _ticket(directory, task_id):
    return directory / "tickets" / f"{task_id}.json"


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _waiting(directory):
    tickets = []
    for path in (directory / "tickets").glob("*.json"):
        item = store.read(path)
        if _alive(item["pid"]):
            tickets.append(item)
        else:
            path.unlink()
    return sorted(tickets, key=lambda item: (item["experimental"], item["sequence"]))


def _enroll(directory, task_id, experimental):
    counter = directory / "sequence.json"
    try:
        sequence = store.read(counter)["sequence"] + 1
    except FileNotFoundError:
        sequence = 1
    store.atomic(counter, {"sequence": sequence})
    entry = {
        "id": task_id,
        "experimental": experimental,
        "sequence": sequence,
        "pid": os.getpid(),
    }
    store.atomic(_ticket(directory, task_id), entry)
    return entry


def enqueue(slot, task_id, experimental=False, launch=None):
    """Accept a ticket before a background worker can begin contending for the slot."""
    directory = _directory(slot)
    with store.lock(directory / "scheduler.lock"):
        entry = _enroll(directory, task_id, experimental)
        if launch is None:
            return
        process = None
        try:
            process = launch()
            entry["pid"] = process.pid
            store.atomic(_ticket(directory, task_id), entry)
            return process
        except BaseException:
            if process is not None:
                process.kill()
                process.wait()
            _ticket(directory, task_id).unlink(missing_ok=True)
            raise


def acquire(slot: Path, task_id, experimental=False, cancel=None):
    """Return the OS lock handle once this ticket reaches the head."""
    directory = _directory(slot)
    scheduler = directory / "scheduler.lock"
    ticket = _ticket(directory, task_id)
    with store.lock(scheduler):
        try:
            entry = store.read(ticket)
        except FileNotFoundError:
            _enroll(directory, task_id, experimental)
        else:
            if entry["pid"] != os.getpid():
                raise RuntimeError("Task is queued by another process")
    granted = False
    try:
        while True:
            if cancel and cancel():
                raise Cancelled("Task cancelled while queued")
            with store.lock(scheduler):
                waiting = _waiting(directory)
                if waiting and waiting[0]["id"] == task_id:
                    if cancel and cancel():
                        raise Cancelled("Task cancelled while queued")
                    try:
                        handle = store.lock(slot, nonblocking=True)
                    except BlockingIOError:
                        pass
                    else:
                        try:
                            if cancel and cancel():
                                raise Cancelled("Task cancelled while queued")
                            ticket.unlink()
                        except BaseException:
                            handle.close()
                            raise
                        granted = True
                        return handle
            time.sleep(0.1)
    finally:
        if not granted:
            with store.lock(scheduler):
                ticket.unlink(missing_ok=True)
