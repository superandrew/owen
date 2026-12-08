"""A public resource gate shared by tasks and external renderers."""
import os
from pathlib import Path
import uuid
from . import config, queue, store


def path():
    return Path(os.environ.get("OWEN_RESOURCE_LOCK", config.ROOT / "state/resource.lock"))


def owner_path():
    return path().with_suffix(".owner.json")


def claim(label):
    owner = {"pid": os.getpid(), "token": uuid.uuid4().hex, "label": label, "started": store.stamp()}
    store.atomic(owner_path(), owner)
    return owner


def release(owner):
    try:
        if store.read(owner_path()).get("token") == owner["token"]:
            owner_path().unlink()
    except (OSError, ValueError):
        pass


def inherited():
    token = os.environ.get("OWEN_RESOURCE_TOKEN")
    if not token:
        return False
    try:
        owner = store.read(owner_path())
        os.kill(owner["pid"], 0)
        return owner.get("token") == token
    except (OSError, ValueError, KeyError):
        return False


def status():
    try:
        handle = store.lock(path(), nonblocking=True)
    except BlockingIOError:
        try:
            owner = store.read(owner_path())
            owner.pop("token", None)
        except (OSError, ValueError):
            owner = None
        return {"busy": True, "holder": owner}
    handle.close()
    return {"busy": False, "holder": None}


def run(command, label):
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        raise ValueError("A resource job needs a command")
    env = os.environ.copy()
    if inherited():
        os.execvpe(command[0], command, env)
    with queue.acquire(path(), uuid.uuid4().hex) as handle:
        owner = claim(label)
        env.update(OWEN_RESOURCE_LOCK=str(path()), OWEN_RESOURCE_TOKEN=owner["token"])
        os.set_inheritable(handle.fileno(), True)
        try:
            os.execvpe(command[0], command, env)
        except BaseException:
            release(owner)
            raise
