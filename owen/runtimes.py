import json
import os
import signal
import subprocess
import time
import urllib.request

from .registry import Model
from .server import build_command
from .process import Cancelled, TimedOut, stop_group


def healthy(profile):
    try:
        with urllib.request.urlopen(profile["base_url"] + "/models", timeout=2) as r:
            ids = [row.get("id") for row in json.load(r).get("data", [])]
        return profile["model_spec"]["model"] in ids
    except (OSError, ValueError, KeyError):
        return False


def start(profile, folder, cancel, lease=None):
    """Start the task's model server; with lease (a queue slot path) the server is recorded
    there while it runs, so a dead slot holder keeps its slot until the server exits."""
    if profile["harness"] == "command":
        return None
    if healthy(profile):
        if profile["manage_server"]:
            raise RuntimeError("The endpoint is already serving a model outside this task; use an explicit unmanaged profile to reuse it without claiming known settings")
        return None
    if not profile["manage_server"]:
        raise RuntimeError("The configured external model is not available")
    # An occupied endpoint is never assumed to be the requested model.
    spec = dict(profile["model_spec"])
    spec["args"] = tuple(spec.get("args", ()))
    spec["env"] = tuple(tuple(x) for x in spec.get("env", ()))
    cmd, extra = build_command(Model(**spec))
    env = os.environ.copy()
    env.update(extra)
    env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    if lease is not None:
        from . import queue
    stream = (folder / "server.log").open("ab")
    try:
        proc = subprocess.Popen(cmd, stdout=stream, stderr=subprocess.STDOUT,
                                start_new_session=True, env=env)
    finally:
        stream.close()
    if lease is not None:
        queue.track(lease, proc.pid)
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
        return proc
    except BaseException:
        stop_group(proc)
        if lease is not None:
            queue.untrack(lease, proc.pid)
        raise


def observations(folder, profile):
    import re
    path = folder / "server.log"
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
    return {"availability": "server_reported", "source": "task-owned Splash server.log",
            "requests": requests, "totals": totals,
            "request_coverage": {"started": starts, "finished_with_tokens": len(requests),
                                 "complete": starts > 0 and starts == len(requests)},
            "decode_tps": [float(rate) for ttft, rate in matches],
            "ttft_s": [float(ttft) for ttft, rate in matches],
            "note": "Native request observations, not the end-to-end software task speed or a cross-runtime quality comparison."}
