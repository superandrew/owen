"""Owen's queue: order waiting tasks and hold up to N execution slots at once.

N is a single global limit for the shared queue: max_concurrent_tasks of the active
production profile, default 1. An experimental --profile-file can never raise it. A slot
stays taken while the task's work runs and is released when the task ends, is cancelled,
stops at a checkpoint or its process dies; if a dead holder left worker children running,
the slot stays taken until those children exit or are stopped.
"""
import json
import os
import time
from pathlib import Path

from . import config, store
from .process import Cancelled


def slot():
    """The queue's lock namespace; OWEN_QUEUE_LOCK can point tests elsewhere."""
    return Path(os.environ.get("OWEN_QUEUE_LOCK", config.ROOT / "state/queue.lock"))


def limit():
    """The one effective concurrency limit for the shared queue.

    Taken from the active production profile (max_concurrent_tasks, default 1), never from
    a task's own profile: an experimental --profile-file cannot make more tasks run."""
    try:
        return config.resolve(config=config.production_config()).get("max_concurrent_tasks", 1)
    except Exception:
        # An unreadable production profile must not wedge the queue: keep the historical limit.
        return 1


def _directory(slot):
    return slot.with_name(f"{slot.name}.queue")


def _ticket(directory, task_id):
    return directory / "tickets" / f"{task_id}.json"


def _lease(directory, task_id):
    return directory / "running" / f"{task_id}.json"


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


def _sweep(directory):
    """Drop tickets and slots whose owner died; every scheduling decision sweeps first.

    A live holder keeps its lease file locked with the OS, so a lease whose lock can be
    taken belongs to a dead process. Its slot is freed only when the recorded worker
    children are gone too; while any of them runs, the slot stays taken.

    Giving a slot back happens outside the scheduler lock, so a listed lease can vanish
    or be unreadable mid-sweep, and a probe must never recreate its file. Such a record
    counts as freed — no holder can still hold a lock on it — while a lock that cannot
    be taken keeps the slot, even if its record cannot be read."""
    for path in (directory / "tickets").glob("*.json"):
        try:
            entry = store.read(path)
        except (FileNotFoundError, ValueError):
            path.unlink(missing_ok=True)  # the ticket vanished mid-sweep; nothing to drop
            continue
        if not _alive(entry["pid"]):
            path.unlink(missing_ok=True)
    for path in (directory / "running").glob("*.json"):
        try:
            handle = store.lock(path, nonblocking=True, create=False)
        except FileNotFoundError:
            continue  # the holder gave the slot back between the listing and this probe
        except BlockingIOError:
            continue  # a live holder still holds the slot
        handle.close()
        try:
            entry = store.read(path)
        except (FileNotFoundError, ValueError):
            entry = {}  # the record vanished or was left partial by a dead writer: freed
        if any(_alive(pid) for pid in entry.get("children", [])):
            continue
        path.unlink(missing_ok=True)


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


class Slot:
    """A granted execution slot, held as an OS lock for as long as the task runs.

    close() gives the slot back; if the holder process dies instead, the OS releases the
    lock and the next scheduling pass sweeps the record once the task's worker children
    are gone."""

    def __init__(self, path, handle):
        self.path = Path(path)
        self.handle = handle

    def track(self, pid):
        """Record a worker child process so the slot outlives a dead holder while it runs."""
        track(self.path, pid)

    def untrack(self, pid):
        untrack(self.path, pid)

    def close(self):
        """Give the slot back: the record disappears before the OS lock is released, so a
        sweep can never meet a released holder's record and never recreates it. Safe to
        call more than once."""
        self.path.unlink(missing_ok=True)
        handle, self.handle = self.handle, None
        if handle is not None:
            handle.close()


def track(lease, pid):
    """Record a running worker child under a lease; a dead holder keeps its slot while it lives."""
    path = Path(lease)
    try:
        entry = store.read(path)
    except FileNotFoundError:
        return  # the slot is already gone; there is nothing to keep taken
    _rewrite(path, dict(entry, children=_union(entry.get("children", []), [pid])))


def untrack(lease, pid):
    path = Path(lease)
    try:
        entry = store.read(path)
    except FileNotFoundError:
        return
    _rewrite(path, dict(entry, children=[p for p in entry.get("children", []) if p != pid]))


def _rewrite(path, entry):
    """Replace a lease record in place: the OS lock is tied to this inode, so renaming is not allowed."""
    with open(path, "r+") as stream:
        stream.write(json.dumps(entry))
        stream.flush()
        os.fsync(stream.fileno())
        stream.truncate()


def _union(previous, added):
    return list(dict.fromkeys([*previous, *added]))


def enqueue(slot, task_id, experimental=False, launch=None):
    """Accept a ticket before a background worker can begin contending for a slot."""
    directory = _directory(slot)
    with store.lock(directory / "scheduler.lock"):
        _sweep(directory)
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


def acquire(slot: Path, task_id, experimental=False, cancel=None, limit=1):
    """Return the slot handle once this ticket is within the first `limit` tasks of the queue.

    A task starts when fewer than `limit` tasks are ahead of it: running holders plus
    higher-priority waiting tickets. That keeps the head of the queue first (regular tasks
    before experimental ones, first-in first-out within each class) while letting up to
    `limit` tasks run at once. `limit` comes from the production profile via limit()."""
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
    limit = max(1, int(limit))
    granted = False
    try:
        while True:
            if cancel and cancel():
                raise Cancelled("Task cancelled while queued")
            with store.lock(scheduler):
                _sweep(directory)
                waiting = _waiting(directory)
                rank = next((i for i, item in enumerate(waiting) if item["id"] == task_id), None)
                running = len(list((directory / "running").glob("*.json")))
                if rank is not None and rank + running < limit:
                    if cancel and cancel():
                        raise Cancelled("Task cancelled while queued")
                    lease = _lease(directory, task_id)
                    store.atomic(lease, {"id": task_id, "pid": os.getpid(), "children": []})
                    try:
                        handle = store.lock(lease, nonblocking=True)
                    except BlockingIOError:
                        lease.unlink(missing_ok=True)
                        raise RuntimeError("Task already holds a slot")
                    try:
                        if cancel and cancel():
                            raise Cancelled("Task cancelled while queued")
                        ticket.unlink()
                    except BaseException:
                        lease.unlink(missing_ok=True)
                        handle.close()
                        raise
                    granted = True
                    return Slot(lease, handle)
            time.sleep(0.1)
    finally:
        if not granted:
            with store.lock(scheduler):
                ticket.unlink(missing_ok=True)