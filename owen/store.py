import fcntl
import json
import os
from pathlib import Path
import tempfile
from datetime import datetime, timezone


def stamp():
    return datetime.now(timezone.utc).isoformat()


def atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def read(path):
    return json.loads(Path(path).read_text())


def update(folder, **fields):
    data = read(Path(folder) / "task.json")
    previous_status = data.get("status")
    previous_finalized = data.get("finalized", False)
    data.update(fields, updated_at=stamp())
    atomic(Path(folder) / "task.json", data)
    terminal = {"needs_input", "awaiting_review", "approved", "rejected", "failed", "cancelled"}
    if "status" in fields and fields["status"] != previous_status:
        if data["status"] in terminal and not data.get("finalized"):
            event(folder, "status_changed", status="finalizing", result_status=data["status"])
        else:
            event(folder, "status_changed", status=data["status"])
    if fields.get("finalized") and not previous_finalized:
        event(folder, "status_changed", status=data["status"])
    return data


def event(folder, kind, **fields):
    row = dict(time=stamp(), kind=kind, **fields)
    with (Path(folder) / "events.jsonl").open("a") as f:
        f.write(json.dumps(row) + "\n")


def lock(path, nonblocking=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    f = path.open("a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
    except BaseException:
        f.close()
        raise
    return f
