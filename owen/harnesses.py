import json
from itertools import product
import os
from pathlib import Path
import re
import shutil
import subprocess

from . import sandbox
from .process import ExplorationLimit, execute


EXPLORATION_MIN_TOOLS = 18
MEDIA_EXTENSIONS = ("png", "jpg", "jpeg", "gif", "webp", "pdf")


def text_only(profile):
    return "--language-only" in profile["model_spec"].get("args", ())


def environment(home):
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TMPDIR") if k in os.environ}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
               XDG_DATA_HOME=str(home / ".local/share"), XDG_CACHE_HOME=str(home / ".cache"),
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_TERMINAL_PROMPT="0", BROWSER="true", NO_COLOR="1", PYTHONDONTWRITEBYTECODE="1")
    return env


def command(profile, prompt, folder, *, opencode_version=None, session=None):
    m = profile["model_spec"]
    name, url = m["model"], profile["base_url"]
    harness = profile["harness"]
    extra = {}
    if harness == "opencode":
        config = {"provider": {"local": {"npm": "@ai-sdk/openai-compatible",
                  "options": {"baseURL": url, "apiKey": "local", "timeout": profile["timeout_s"] * 1000},
                  "models": {name: {"name": m["name"], "limit": {
                      "context": m["ctx"], "output": min(profile["max_output_tokens"], m["ctx"])}}}}},
                  "autoupdate": False, "share": "disabled"}
        if text_only(profile):
            patterns = ["*." + "".join(letters) for ext in MEDIA_EXTENSIONS
                        for letters in product(*[(c, c.upper()) for c in ext])]
            version = re.search(r"\bv?(\d+)\.", opencode_version or "")
            if version and int(version[1]) >= 2:
                config["permissions"] = [{"action": "read", "resource": p, "effect": "deny"} for p in patterns]
            else:
                config["permission"] = {"read": dict.fromkeys(patterns, "deny")}
            prompt = ("The active model accepts text only. Keep generated images and PDFs as artifacts "
                      "for independent review. Use text output from tools and report any required "
                      "verification that you cannot perform.\n\n" + prompt)
        extra["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
        cmd = ["opencode", "run", "--standalone", "--model", f"local/{name}", "--format", "json", "--auto"]
        if session:
            cmd += ["--session", session]
        cmd.append(prompt)
    elif harness == "qwen":
        cmd = ["qwen", "--auth-type", "openai", "--openai-base-url", url,
               "--openai-api-key", "local", "--model", name, "--approval-mode", "yolo", "--output-format", "json",
               "--max-session-turns", "30", "--max-tool-calls", "100",
               "--max-wall-time", str(profile["timeout_s"]), prompt]
        extra.update(QWEN_CODE_MAX_OUTPUT_TOKENS=str(min(profile["max_output_tokens"], m["ctx"])),
                     QWEN_CODE_API_TIMEOUT_MS=str(profile["timeout_s"] * 1000))
    elif harness == "aider":
        settings = folder / "aider-settings.yml"
        settings.write_text(f"- name: openai/{name}\n  use_temperature: false\n")
        cmd = ["aider", "--model", f"openai/{name}", "--yes-always", "--no-auto-commits",
               "--no-gitignore", "--no-check-update", "--analytics-disable", "--no-detect-urls",
               "--map-tokens", "2048", "--model-settings-file", str(settings),
               "--chat-history-file", str(folder / "aider.md"),
               "--input-history-file", str(folder / "aider-input.txt"), "--message", prompt]
        extra.update(OPENAI_API_BASE=url, OPENAI_API_KEY="local")
    else:
        cmd = [s.replace("{workspace}", str(folder / "workspace")).replace(
            "{request}", str(folder / "request.json")) for s in profile.get("command", [])]
        if not cmd:
            raise ValueError("Explicit command profile needs command")
    return cmd, extra


def events(text):
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def exploration_guard(log, seconds, has_changes, on_threshold=None):
    """Report, once, that the worker explored past the threshold without changing the workspace.

    The threshold is a signal for the supervisor, not a verdict: the worker keeps going until
    the wall-time budget, a requested checkpoint or a cancel (8 Dec review in owen-review.md).
    Without on_threshold the old behaviour remains available: raise ExplorationLimit.
    """
    next_check = seconds
    log_size = 0
    done = False

    def watch(elapsed):
        nonlocal next_check, log_size, done
        if done or elapsed < next_check:
            return
        next_check = elapsed + 2
        size = log.stat().st_size
        if size == log_size:
            return
        log_size = size
        completed_calls = 0
        for event in events(log.read_text(errors="replace")):
            part = event.get("part")
            state = part.get("state") if isinstance(part, dict) else None
            if event.get("type") == "tool_use" and isinstance(state, dict) and state.get("status") == "completed":
                completed_calls += 1
        if completed_calls >= EXPLORATION_MIN_TOOLS:
            done = True
            if has_changes():
                return
            message = f"No workspace changes after {round(elapsed)} s and {completed_calls} completed tool calls"
            if on_threshold is None:
                raise ExplorationLimit(message)
            on_threshold(round(elapsed), completed_calls, message)

    return watch


def step_boundary(log):
    """True when the OpenCode worker is between model steps (none open), read from its JSON log.

    The log is parsed incrementally from the last complete line, so the known state survives
    arbitrarily long tool output lines (Codex review, 8 Dec).
    """
    state = {"offset": 0, "open": False}

    def at_boundary():
        try:
            size = log.stat().st_size
        except FileNotFoundError:
            return not state["open"]
        if size < state["offset"]:  # a new log replaced the old one
            state.update(offset=0, open=False)
        if size > state["offset"]:
            with log.open("rb") as stream:
                stream.seek(state["offset"])
                chunk = stream.read(size - state["offset"])
            end = chunk.rfind(b"\n")
            if end >= 0:
                for event in events(chunk[:end + 1].decode(errors="replace")):
                    kind = event.get("type")
                    if kind == "step_start":
                        state["open"] = True
                    elif kind in ("step_finish", "error"):
                        state["open"] = False
                state["offset"] += end + 1
        return not state["open"]

    return at_boundary


def session_id(log):
    """The OpenCode session recorded in a worker log, or None."""
    if not log.is_file():
        return None
    for event in events(log.read_text(errors="replace")):
        sid = event.get("sessionID")
        if isinstance(sid, str) and sid:
            return sid
    return None


def run(profile, prompt, folder, cancel, *, has_changes=None, opencode_version=None,
        stop_requested=None, on_threshold=None, session=None, timeout=None, lease=None):
    """Run the worker; timeout overrides the profile budget for one attempt (the local correction
    shares the task's remaining worker time budget with the attempt before it)."""
    cmd, extra = command(profile, prompt, folder, opencode_version=opencode_version, session=session)
    home = folder / "worker-home"
    home.mkdir(exist_ok=True)
    env = environment(home)
    env.update(extra, PWD=str(folder / "workspace"))
    # The worker phase runs inside the OS sandbox: its temp directory belongs to the task,
    # and a worker that cannot be confined must fail instead of running unconfined.
    tmp = folder / "tmp"
    tmp.mkdir(exist_ok=True)
    env["TMPDIR"] = str(tmp)
    tool_names = [profile["harness"]]
    if profile["harness"] == "command":
        tool_names.insert(0, cmd[0])
    cmd = sandbox.wrap(cmd, folder=folder, tool_names=tool_names)
    log = folder / "worker.log"
    exploration_s = profile.get("exploration_timeout_s", 0)
    guard = None
    opencode = profile["harness"] == "opencode"
    if opencode and exploration_s and has_changes is not None and not has_changes():
        guard = exploration_guard(log, exploration_s, has_changes, on_threshold)
    code = execute(cmd, str(folder / "workspace"), env, log,
                   profile["timeout_s"] if timeout is None else timeout, cancel, profile["max_log_bytes"], watch=guard,
                   stop_requested=stop_requested,
                   at_boundary=step_boundary(log) if opencode else None,
                   grace=profile.get("stop_grace_s", 300), lease=lease)
    return code, observed_usage(profile, folder)


def observed_usage(profile, folder, *, interrupted=False):
    usage = {"availability": "unavailable", "input_tokens": None, "output_tokens": None,
             "cache_read_tokens": None, "source": None}
    if not interrupted and profile["harness"] == "aider" and (folder / "aider.md").exists():
        pairs = re.findall(r"> Tokens:\s+([\d.]+[kK]?) sent,\s+([\d.]+[kK]?) received",
                           (folder / "aider.md").read_text(errors="replace"))
        def number(s):
            return int(float(s[:-1]) * 1000) if s[-1:].lower() == "k" else int(float(s))
        if pairs:
            usage.update(availability="estimated", input_tokens=sum(number(a) for a,b in pairs),
                         output_tokens=sum(number(b) for a,b in pairs), source="aider rounded transcript")
    if profile["harness"] in ("opencode", "qwen") and (folder / "worker.log").is_file():
        usage = structured_usage((folder / "worker.log").read_text(errors="replace"), profile["harness"])
    return usage


def installed():
    return {name: shutil.which(name) for name in ("opencode", "qwen", "aider",
              "splash", "mlx_lm.server", "llama-server", "ollama", "git")}


def vision_rejected(profile, log):
    if profile["harness"] != "opencode" or not log.exists():
        return False
    for line in reversed(log.read_text(errors="replace").splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        part = event.get("part")
        if event.get("type") == "step_finish" and isinstance(part, dict) and part.get("reason") == "stop":
            return False
        if event.get("type") == "error":
            error = event.get("error")
            return (isinstance(error, dict) and error.get("type") == "provider.invalid-request"
                    and "image input is not supported" in str(error.get("message", "")).casefold())
    return False


def structured_usage(text, harness):
    records = []
    seen = set()
    for event in events(text):
        part = event.get("part") or {}
        if harness == "opencode" and isinstance(part, dict) and part.get("type") == "step-finish":
            tokens = part.get("tokens")
            key = part.get("id")
        elif harness == "qwen" and event.get("type") == "result":
            tokens = event.get("usage")
            key = event.get("session_id") or event.get("sessionId")
        else:
            continue
        if not isinstance(tokens, dict) or not any(k in tokens for k in ("input", "input_tokens", "prompt_tokens")):
            continue
        key = key or json.dumps(tokens, sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        records.append(tokens)
    if not records:
        return {"availability": "unavailable", "input_tokens": None, "output_tokens": None,
                "cache_read_tokens": None, "source": harness + " JSON log: no supported usage record"}
    return {"availability": "partial", "input_tokens": None, "output_tokens": None, "cache_read_tokens": None,
            "observed_input_tokens": sum(
                r.get("input", r.get("input_tokens", r.get("prompt_tokens", 0))) for r in records),
            "observed_output_tokens": sum(r.get("output", r.get("output_tokens", r.get("completion_tokens", 0))) for r in records),
            "observed_cache_read_tokens": sum(r.get("cache", {}).get("read", r.get("cached_input_tokens", 0)) for r in records),
            "raw": records, "source": harness + " JSON log",
            "note": "Observed step usage only; auxiliary requests may be absent. Raw counters retained; never claim complete task usage from these records alone."}


def identity(profile, folder):
    if profile["harness"] == "command":
        return {"scope": "test fixture", "tools": {}}
    runtime = {"splash":"splash", "mlx":"mlx_lm.server", "llama":"llama-server", "ollama":"ollama"}.get(profile["model_spec"]["backend"])
    tools = {}
    home = folder / "worker-home"
    env = environment(home)
    env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    for name in filter(None, (profile["harness"], runtime)):
        executable = shutil.which(name)
        data = {"path": executable, "version": None}
        if executable:
            stat = Path(executable).stat()
            data.update(size=stat.st_size, modified_ns=stat.st_mtime_ns)
            log = folder / ("version-" + name.replace(".", "-") + ".log")
            try:
                code = execute([executable, "--version"], str(folder), env, log, 3, max_log_bytes=16384)
                if code == 0:
                    data["version"] = log.read_text(errors="replace").strip()[:500]
            except Exception:
                pass
        tools[name] = data
    return {"scope": "observed installed executables; unsupported version flags remain null", "tools": tools}
