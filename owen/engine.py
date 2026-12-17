import fnmatch
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from . import config, frontier, harnesses, runtimes, sandbox, store, queue, __version__
from .process import child_python, execute, pinned_env, Cancelled, ExplorationLimit, Limited, StopRequested, TimedOut

# checkpoint: the worker stopped (budget or request) without a verified patch; work and
# session are kept and the supervisor decides: continue (optionally with a note) or cancel.
TERMINAL = {"needs_input", "awaiting_review", "approved", "rejected", "failed", "cancelled", "checkpoint"}
RESUMABLE = {"checkpoint", "needs_input"}
SCHEMA = 1


class SessionMismatch(Limited):
    """A continued run did not reopen the recorded OpenCode session."""


class SessionUnconfirmed(SessionMismatch):
    """A continued run produced no session identity, so the resume is not confirmed."""


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def git(repo, *args):
    p = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    if p.returncode:
        raise RuntimeError(p.stderr.decode(errors="replace").strip() or "Git operation failed")
    return p.stdout


def validate_lines(value, field, *, required=False):
    if (not isinstance(value, list) or (required and not value)
            or any(not isinstance(item, str) or not item.strip() for item in value)):
        description = "a nonempty list" if required else "a list"
        raise ValueError(f"{field} must be {description} of nonempty strings")
    return value


def validate(request):
    if not isinstance(request, dict) or not isinstance(request.get("goal"), str) or not request["goal"].strip():
        raise ValueError("Request needs a nonempty goal")
    unknown = set(request) - {"goal", "acceptance", "checks", "setup", "allowed_paths", "protected_paths", "context",
                              "allow_empty", "review_checks"}
    if unknown:
        raise ValueError("Unknown request fields: " + ", ".join(sorted(unknown)))
    validate_lines(request.get("checks"), "checks", required=True)
    for field in ("allowed_paths", "protected_paths"):
        paths = request.get(field, ["**"] if field == "allowed_paths" else [])
        if not isinstance(paths, list) or any(not isinstance(s, str) or s.startswith("/") or ".." in Path(s).parts for s in paths):
            raise ValueError(f"Invalid {field}")
        request[field] = paths
    if not isinstance(request.get("acceptance", ""), str):
        raise ValueError("acceptance must be text")
    if not isinstance(request.get("allow_empty", False), bool):
        raise ValueError("allow_empty must be a boolean")
    mandatory = ["AGENTS.md", "**/AGENTS.md", "CLAUDE.md", "**/CLAUDE.md",
                 ".claude/*", "**/.claude/*", ".codex/*", "**/.codex/*",
                 ".agents/*", "**/.agents/*", ".cursor/*", "**/.cursor/*"]
    request["protected_paths"] = sorted(set(request["protected_paths"] + mandatory))
    request["setup"] = validate_lines(request.get("setup", []), "setup")
    if "review_checks" in request:
        validate_lines(request["review_checks"], "review_checks")
    return request


def configure_project(repo, checks=None, setup=None):
    repo = Path(repo).expanduser().resolve()
    if checks is None and setup is None:
        raise ValueError("Supply checks, setup, or both")
    path = config.project_path(repo)
    with store.lock(path.with_suffix(".lock")):
        settings = store.read(path) if path.is_file() else {}
        if checks is not None:
            settings["checks"] = validate_lines(checks, "checks", required=True)
        if setup is not None:
            settings["setup"] = validate_lines(setup, "setup")
        store.atomic(path, settings)
    return {"repository": str(repo), "stored_outside_project": True}


def task_dir(task_id, root=None):
    if not isinstance(task_id, str) or len(task_id) != 32 or any(c not in "0123456789abcdef" for c in task_id):
        raise ValueError("Invalid task identifier")
    return Path(root or config.state_root()) / "tasks" / task_id


def build_identity():
    if config.CODE_ROOT.is_file():
        return hashlib.sha256(config.CODE_ROOT.read_bytes()).hexdigest()
    digest = hashlib.sha256()
    for path in sorted((config.CODE_ROOT / "owen").glob("*.py")):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def submit(repo, request, profile=None, profile_file=None, root=None, background=True, *, enqueue=False):
    repo = Path(repo).expanduser().resolve()
    actual = Path(git(repo, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    if repo != actual:
        raise ValueError("Repository must name its root directory")
    if git(repo, "status", "--porcelain", "--untracked-files=all").strip():
        raise ValueError("Source repository has uncommitted changes; preserve or commit them before submitting")
    request = dict(request)
    project_path = config.project_path(repo)
    if project_path.is_file():
        project = store.read(project_path)
        for key in ("checks", "setup", "allowed_paths", "protected_paths"):
            if key not in request and key in project:
                request[key] = project[key]
    request = validate(request)
    resolved = config.resolve(profile, profile_file)
    root = Path(root or config.state_root()).resolve()
    task_id = uuid.uuid4().hex
    folder = task_dir(task_id, root)
    folder.mkdir(parents=True)
    store.atomic(folder / "request.json", request)
    store.atomic(folder / "profile.json", resolved)
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    meta = {"schema": SCHEMA, "id": task_id, "status": "queued", "created_at": store.stamp(),
            "updated_at": store.stamp(), "source_repo": str(repo), "base_commit": base,
            "review_checks": request.get("review_checks", []),
            "engine_version": __version__, "engine_build": build_identity(),
            "profile_sha256": hashlib.sha256((folder / "profile.json").read_bytes()).hexdigest(),
            "goal": request["goal"], "profile": resolved["name"], "harness": resolved["harness"],
            "request_sha256": hashlib.sha256((folder / "request.json").read_bytes()).hexdigest(),
            "attempts": [], "checks": [], "usage": {"availability": "unavailable", "scope": "local_worker"},
            "supervisor_usage": {"availability": "unavailable", "scope": "requires external transcript attribution"},
            "savings": "not_demonstrated", "finalized": False, "approved": False, "experimental": profile_file is not None,
            "artifacts": {"workspace": str(folder / "workspace"), "patch": str(folder / "diff.patch"), "events": str(folder / "events.jsonl"),
                          "log": str(folder / "worker.log")}}
    store.atomic(folder / "task.json", meta)
    store.event(folder, "submitted")
    _dispatch(folder, task_id, root, meta["experimental"], background=background, enqueue=enqueue, locked=False)
    return meta


def _dispatch(folder, task_id, root, experimental, *, background, enqueue, locked):
    """Queue a task for a worker process (background) or for an inline work() call (enqueue)."""
    if background:
        with (folder / "engine.log").open("ab") as log:
            env = pinned_env(config.CODE_ROOT)

            def launch():
                # The worker runs the launching build: -P and PYTHONPATH keep any owen
                # package in the working directory from shadowing it, and the task folder
                # is the neutral working directory.
                return subprocess.Popen(child_python("-m", "owen.cli", "_work", task_id,
                                                     "--state", str(root)), env=env, cwd=str(folder),
                                        stdin=subprocess.DEVNULL,
                                        stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

            try:
                if locked:
                    proc = queue.enqueue(queue.slot(), task_id, experimental, launch)
                else:
                    with store.lock(folder / "task.lock"):
                        proc = queue.enqueue(queue.slot(), task_id, experimental, launch)
                store.update(folder, worker_pid=proc.pid)
            except Exception as exc:
                store.update(folder, status="failed", reason=str(exc), finished_at=store.stamp(), finalized=True)
                raise
    elif enqueue:
        try:
            queue.enqueue(queue.slot(), task_id, experimental)
        except Exception as exc:
            store.update(folder, status="failed", reason=str(exc), finished_at=store.stamp(), finalized=True)
            raise


def prompt_for(request):
    brief = {key: value for key, value in request.items() if key != "setup"}
    preparation = ("Owen completed the configured project setup. Use the prepared workspace. "
                   if request.get("setup") else "")
    return (preparation + "Complete the software task described below. Read this repository and its instructions. "
            "Choose and implement the solution and meaningful tests yourself. "
            "Do not submit Owen tasks recursively, commit, change Git configuration, weaken existing checks, "
            "or edit protected paths. Work only in this workspace. Do not install or update global tools "
            "or download model weights; keep any task dependencies project-local. "
            "Use the supplied automated checks and prepared tools. Start with the narrowest relevant code "
            "and validate a small candidate when that can answer the question. "
            "Questions are only for missing requirements or prerequisites that prevent implementation or "
            "the automated checks. If blocked, state the concrete question and stop. "
            "Independent checks assigned to the reviewer in review_checks belong to the reviewer. "
            "Report any further checks the reviewer should perform as review_checks, and continue the "
            "implementation and automated checks when you have enough information. "
            "End the final response with one line starting OWEN_RESULT followed by a JSON object "
            "with summary (text), questions (list of blocking questions), and optional review_checks "
            "(list of independent verifications for the reviewer). This is reporting metadata, not source code. "
            "Run the acceptance checks. Report what changed, verification, limitations, and any question.\n\n"
            + json.dumps(brief, ensure_ascii=False, indent=2))


def continuation_prompt(continuation):
    note = (continuation.get("note") or "").strip()
    head = ("Owen resumed this session after a checkpoint. The workspace is exactly as you left it. "
            if continuation.get("reason") != "needs_input" else
            "Owen resumed this session with the supervisor's answer. ")
    guidance = f"Supervisor note:\n{note}\n\n" if note else ""
    return (head + guidance +
            "Continue the same task under the same rules. Make the change, run the acceptance checks, "
            "and end the final response with the OWEN_RESULT line as before.")


def log_tail(path, limit=8192):
    """The bounded end of a log file; the full log stays at its path for the worker and the reviewer."""
    try:
        with open(path, "rb") as stream:
            stream.seek(max(0, os.path.getsize(path) - limit))
            return stream.read().decode(errors="replace").strip()
    except OSError:
        return "(no output captured)"


def correction_prompt(request, failures):
    """One local correction: the same goal and rules plus the failing checks' relevant output.

    The engine returns the observable failure of the delivered patch; it never dictates a solution.
    """
    blocks = [f"Acceptance check: {failure['command']}\nExit code: {failure['returncode']}\n"
              f"Output (end of {failure['log']}; the full log is kept at that path):\n{log_tail(failure['log'])}"
              for failure in failures]
    return ("Owen is giving this task one local correction. The patch you delivered did not pass its "
            "acceptance checks, so the task is not complete yet. This is a fresh worker session; the "
            "workspace is exactly as you left it, failed patch included. Correct the work in place "
            "under the same goal, the same base commit and the same rules. "
            "The failing checks and their relevant output follow.\n\n"
            + "\n\n".join(blocks) + "\n\n" + prompt_for(request))


def collect(folder, base):
    workspace = folder / "workspace"
    git(workspace, "add", "-N", "--all", "--", ".")
    diff = git(workspace, "diff", "--binary", base, "--", ".")
    paths = git(workspace, "diff", "--name-only", "-z", base, "--", ".").decode().split("\0")
    head = git(workspace, "rev-parse", "HEAD").decode().strip()
    (folder / "diff.patch").write_bytes(diff)
    return [s for s in paths if s], head


def exclude_setup_outputs(tree):
    """Keep files that project setup created out of the patch (they are environment, not work).

    Untracked paths present right after setup are added to the clone's own info/exclude, anchored,
    so the worker's diff and the clean-clone verification leave them out in the same way.
    """
    created = git(tree, "ls-files", "-z", "--others", "--exclude-standard", "--directory").decode().split("\0")
    created = [p for p in created if p]
    if not created:
        return []
    exclude = Path(tree) / git(tree, "rev-parse", "--git-path", "info/exclude").decode().strip()
    exclude.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Created by Owen project setup"] + ["/" + "".join("\\" + c if c in "*?[]!#\\" else c for c in p)
                                                   for p in created]
    with exclude.open("a") as stream:
        stream.write("\n" + "\n".join(lines) + "\n")
    return created


def forbidden_paths(changed, request):
    return [p for p in changed if
            not any(fnmatch.fnmatchcase(p, pat) for pat in request["allowed_paths"]) or
            any(fnmatch.fnmatchcase(p, pat) for pat in request["protected_paths"])]


def machine_snapshot():
    import platform
    result = {"system": platform.system(), "release": platform.release(),
              "thermal_pressure": None}
    if sys.platform == "darwin":
        try:
            p = subprocess.run(["/usr/bin/notifyutil", "-g", "com.apple.system.thermalpressurelevel"],
                               capture_output=True, text=True, timeout=2)
            if p.returncode == 0 and p.stdout.strip():
                result["thermal_pressure"] = p.stdout.split()[-1]
        except (OSError, subprocess.SubprocessError):
            pass
    return result


def work(task_id, root=None, run_harness=None):
    import resource
    existing = store.read(task_dir(task_id, root) / "task.json")
    if existing.get("finalized") and existing["status"] in TERMINAL:
        return existing
    if existing["status"] in TERMINAL:
        raise RuntimeError("Interrupted finalization: inspect artifacts and resubmit explicitly")
    started = time.monotonic()
    result = _work(task_id, root, run_harness)
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    peak_bytes = int(peak if sys.platform == "darwin" else peak * 1024)
    return store.update(task_dir(task_id, root), finalized=True,
                        machine_after=machine_snapshot(),
                        native_metrics=runtimes.observations(task_dir(task_id, root), store.read(task_dir(task_id, root) / "profile.json")),
                        execution_s=round(time.monotonic()-started, 3),
                        memory={"peak_child_rss_bytes": peak_bytes, "gpu_peak_bytes": None,
                                "availability": "partial",
                                "scope": "largest exited child RSS over this worker process lifetime; not summed unified/GPU memory"})


def _work(task_id, root=None, run_harness=None):
    root = Path(root or config.state_root()).resolve()
    folder = task_dir(task_id, root)
    with store.lock(folder / "task.lock"):
        meta = store.read(folder / "task.json")
        if meta["status"] in TERMINAL:
            return meta
        if meta["status"] != "queued":
            raise RuntimeError("Interrupted task: inspect artifacts and resubmit explicitly")
        profile = store.read(folder / "profile.json")
        request = store.read(folder / "request.json")
        cancel = lambda: (folder / "cancel").exists()
        server = None
        handle = None
        waiting_since = time.monotonic()
        started = None
        session = None
        try:
            store.update(folder, status="waiting_for_turn", worker_pid=os.getpid())
            # The limit is one global value from the active production profile, never this
            # task's own (possibly experimental) profile.
            handle = queue.acquire(queue.slot(), task_id, meta.get("experimental", False), cancel, queue.limit())
            lease = handle.path
            store.update(folder, status="preparing", queue_s=round(time.monotonic()-waiting_since, 3))
            workspace = folder / "workspace"
            continuation = meta.get("continuation")
            if continuation:
                # A continued task keeps its workspace, setup and session as the worker left them.
                store.update(folder, continuation=None)
                if not workspace.is_dir():
                    raise RuntimeError("Continued task has no workspace")
            else:
                git(folder, "clone", "--quiet", "--no-local", "--no-hardlinks",
                    meta["source_repo"], str(workspace))
                git(workspace, "checkout", "--quiet", "--detach", meta["base_commit"])
            home = folder / "worker-home"
            home.mkdir(exist_ok=True)
            setup_logs = []
            for i, setup in enumerate([] if continuation else request["setup"]):
                logfile = folder / f"setup-{i}.log"
                setup_logs.append(str(logfile))
                store.update(folder, artifacts=dict(meta["artifacts"], setup_logs=setup_logs))
                rc = execute(["/bin/sh", "-c", setup], str(workspace), harnesses.environment(home),
                             logfile, min(300, profile["timeout_s"]), cancel,
                             profile["max_log_bytes"], lease=lease)
                if rc:
                    return store.update(folder, status="failed", failure_code="setup_failed",
                                        failure_phase="preparing", reason=f"Project setup step {i + 1} exited with code {rc}",
                                        finished_at=store.stamp())
            if request["setup"] and not continuation:
                store.update(folder, setup_outputs=exclude_setup_outputs(workspace))
            identity = harnesses.identity(profile, folder)
            opencode_version = identity.get("tools", {}).get("opencode", {}).get("version")
            store.update(folder, tool_identity=identity, status="starting_model")
            server = runtimes.start(profile, folder, cancel)
            store.update(folder, server_reused=server is None or server.reused,
                         machine_before=machine_snapshot())
            first = len(store.read(folder / "task.json")["attempts"]) + 1
            worker_elapsed = 0.0  # worker-phase seconds consumed; a correction shares this budget
            correction = None     # failing-check records granted to the next attempt, once per task
            for attempt in range(first, first + profile["max_attempts"]):
                if cancel():
                    raise Cancelled("Task cancelled")
                store.update(folder, status="running")
                resume = continuation if continuation and attempt == first else None
                session = resume.get("session") if resume else None
                budget, extra = None, {}
                if correction is not None:
                    # The correction shares the task's worker time budget with the attempt before it.
                    budget = max(profile["timeout_s"] - worker_elapsed, 0.0)
                    extra = {"local_correction": True, "failed_checks": [c["command"] for c in correction],
                             "worker_budget_s": round(budget, 3)}
                store.event(folder, "attempt_started", attempt=attempt,
                            **({"resumed_session": session} if session else {}), **extra)
                started = time.monotonic()
                meta = store.read(folder / "task.json")
                attempts = meta["attempts"] + [{"attempt": attempt, "status": "running", "started_at": store.stamp(),
                                               "usage": {"availability": "unavailable"},
                                               **({"resumed_session": session, "note": bool(resume.get("note"))}
                                                  if resume else {})}]
                store.update(folder, attempts=attempts)
                if (folder / "worker.log").exists():
                    # Keep every segment of the conversation; worker.log is always the current one.
                    os.replace(folder / "worker.log", folder / f"worker-{attempt - 1}.log")
                prompt = (correction_prompt(request, correction) if correction is not None else
                          continuation_prompt(resume) if resume else prompt_for(request))
                run_started = time.monotonic()
                if run_harness is None:
                    def has_changes():
                        return bool(git(workspace, "status", "--porcelain", "--untracked-files=all").strip())

                    def threshold(elapsed, calls, message):
                        store.event(folder, "exploration_threshold", elapsed_s=elapsed, tool_calls=calls, note=message)
                        store.update(folder, exploration_threshold_s=elapsed)

                    code, usage = harnesses.run(profile, prompt, folder, cancel,
                                                has_changes=None if request.get("allow_empty") else has_changes,
                                                opencode_version=opencode_version,
                                                stop_requested=lambda: (folder / "checkpoint").exists(),
                                                on_threshold=threshold, session=session, timeout=budget, lease=lease)
                else:
                    code, usage = run_harness(profile, prompt, folder, cancel)
                worker_elapsed += time.monotonic() - run_started
                _record_session(folder, profile, session)
                changed, head = collect(folder, meta["base_commit"])
                forbidden = forbidden_paths(changed, request)
                final = final_response(folder, request.get("review_checks", ()))
                store.update(folder, **final)
                if harnesses.vision_rejected(profile, folder / "worker.log"):
                    attempts[-1].update(status="finished", harness_returncode=code, usage=usage,
                                        duration_s=round(time.monotonic()-started, 3), checks_passed=None)
                    return store.update(folder, status="failed", failure_code="vision_unavailable",
                                        failure_phase="running",
                                        reason="The current model rejected image input. Use a text description or a vision-capable profile.",
                                        attempts=attempts, usage=total_usage(attempts), checks=[], checks_passed=None,
                                        changed_paths=changed, forbidden_paths=forbidden, worker_committed=head != meta["base_commit"],
                                        empty_diff=not changed, patch_available=bool(changed), finished_at=store.stamp())
                if final.get("questions"):
                    row = {"attempt": attempt, "status": "needs_input", "harness_returncode": code,
                           "duration_s": round(time.monotonic()-started, 3), "usage": usage,
                           "checks_passed": None}
                    current = store.read(folder / "task.json")
                    attempts = current["attempts"][:-1] + [row]
                    return store.update(folder, status="needs_input", attempts=attempts,
                                        usage=total_usage(attempts), changed_paths=changed,
                                        forbidden_paths=forbidden, empty_diff=not changed, patch_available=bool(changed),
                                        finished_at=store.stamp())
                checks = []
                attempts[-1].update(harness_returncode=code, usage=usage)
                store.update(folder, status="checking", attempts=attempts, usage=total_usage(attempts), checks=checks)
                for i, check in enumerate(request["checks"]):
                    logfile = folder / f"check-{attempt}-{i}.log"
                    # Checks have their own budget: a worker that finished late still gets its checks run.
                    rc = execute(["/bin/sh", "-c", check], str(workspace), harnesses.environment(folder / "worker-home"),
                                 logfile, profile.get("check_timeout_s", 300), cancel, profile["max_log_bytes"], lease=lease)
                    checks.append({"command": check, "returncode": rc, "log": str(logfile)})
                    store.update(folder, checks=checks)
                # Checks can change files as well.
                changed, head = collect(folder, meta["base_commit"])
                forbidden = forbidden_paths(changed, request)
                valid = not forbidden and head == meta["base_commit"] and all(c["returncode"] == 0 for c in checks)
                row = {"attempt": attempt, "harness_returncode": code, "duration_s": round(time.monotonic()-started, 3),
                       "usage": usage, "checks_passed": valid}
                meta = store.read(folder / "task.json")
                attempts = meta["attempts"][:-1] + [dict(row, status="finished")]
                store.update(folder, attempts=attempts, usage=total_usage(attempts), checks=checks,
                             changed_paths=changed, forbidden_paths=forbidden, worker_committed=head != meta["base_commit"],
                             empty_diff=not changed, patch_available=bool(changed))
                store.event(folder, "attempt_finished", **row)
                if (not changed and not request.get("allow_empty", False) and head == meta["base_commit"]
                        and (valid or code or attempt == profile["max_attempts"])):
                    return store.update(folder, status="failed", checks_passed=valid, failure_code="no_changes",
                                        failure_phase="checking",
                                        reason="No changes produced for a task that requires a patch",
                                        finished_at=store.stamp())
                if valid:
                    return _settle_finished(folder, meta, request, profile, cancel, lease=lease)
                if code or forbidden or head != meta["base_commit"]:
                    break
                # One local correction before returning to the supervisor: a delivered patch whose
                # acceptance checks fail gets exactly one further attempt with the failing checks'
                # relevant output — the same goal, base commit and rules, a fresh worker session in
                # the same workspace with the failed patch still present, and the remaining worker
                # time budget. Only a check that ran and failed qualifies (a check that could not
                # start or timed out never reaches a return code here); cancels, requested
                # checkpoints, policy violations, setup and infrastructure errors end elsewhere.
                ran_and_failed = [c for c in checks if c["returncode"] not in (0, None)]
                if (correction is not None or not ran_and_failed or not changed
                        or len(meta["attempts"]) >= profile["max_attempts"]):
                    break  # at most one correction per task, and only for a delivered patch
                if cancel():
                    raise Cancelled("Task cancelled")
                if (folder / "checkpoint").exists():
                    break  # a requested checkpoint ends the run; no correction follows it
                if profile["timeout_s"] - worker_elapsed <= 0:
                    break  # the task's worker time budget is exhausted
                previous = folder / f"patch-attempt-{attempt}.patch"
                previous.write_bytes((folder / "diff.patch").read_bytes())
                correction = ran_and_failed
                store.update(folder, local_correction=True)
                store.event(folder, "local_correction", attempt=attempt, patch=str(previous),
                            failed_checks=[c["command"] for c in correction])
            return store.update(folder, status="failed", checks_passed=False,
                                reason=("acceptance checks failed again after one local correction"
                                        if correction is not None else "acceptance_or_policy_failed"),
                                finished_at=store.stamp())
        except Exception as exc:
            latest = store.read(folder / "task.json")
            attempts = latest.get("attempts", [])
            cancelled = isinstance(exc, Cancelled)
            details = {"failure_phase": latest["status"]}
            if attempts and attempts[-1].get("status") == "running":
                usage = attempts[-1]["usage"]
                if usage["availability"] == "unavailable":
                    try:
                        usage = harnesses.observed_usage(profile, folder, interrupted=True)
                    except (OSError, ValueError, TypeError):
                        pass
                stopped = isinstance(exc, (TimedOut, StopRequested, ExplorationLimit, SessionMismatch))
                attempts[-1].update(status="cancelled" if cancelled else ("stopped" if stopped else "interrupted"),
                                    error=str(exc), usage=usage, duration_s=round(time.monotonic()-started, 3))
            if latest["status"] == "running" and isinstance(exc, (TimedOut, StopRequested, ExplorationLimit, SessionMismatch)):
                store.update(folder, attempts=attempts, usage=total_usage(attempts))
                _record_session(folder, profile, session, strict=False)
                return _settle_stop(folder, meta, request, profile, cancel, exc, lease=lease)
            if latest["status"] == "checking" and isinstance(exc, TimedOut):
                # The worker finished; one of its checks ran past check_timeout_s. Keep the candidate.
                details["failure_code"] = "check_timeout"
            elif isinstance(exc, TimedOut):
                details["failure_code"] = "timeout"
            elif isinstance(exc, ExplorationLimit):
                details["failure_code"] = "exploration_limit"
            elif isinstance(exc, sandbox.SandboxUnavailable):
                details["failure_code"] = "sandbox_unavailable"
            if cancelled or "failure_code" in details:
                details.update(patch_available=None, empty_diff=None, checks_passed=None)
                if (folder / "workspace").exists():
                    try:
                        changed, head = collect(folder, meta["base_commit"])
                    except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError):
                        pass
                    else:
                        details.update(changed_paths=changed, patch_available=bool(changed), empty_diff=not changed,
                                       forbidden_paths=forbidden_paths(changed, request),
                                       worker_committed=head != meta["base_commit"])
                        if changed and isinstance(exc, TimedOut) and details["failure_code"] == "timeout":
                            details["failure_code"] = "timeout_with_patch"
                elif latest["status"] == "waiting_for_turn":
                    details.update(queue_s=round(time.monotonic()-waiting_since, 3), patch_available=False,
                                   empty_diff=True, changed_paths=[])
            return store.update(folder, status="cancelled" if cancelled else "failed", reason=str(exc),
                                attempts=attempts, usage=total_usage(attempts), finished_at=store.stamp(), **details)
        finally:
            if server is not None:
                # A shared managed server outlives this task: releasing the lease is all this
                # task owes it, and its supervisor stops the server once no task uses it. The
                # server is not a tracked worker child, so it never keeps this slot taken.
                server.release()
            if handle is not None:
                handle.close()
            workspace = folder / "workspace"
            if workspace.exists() and not (folder / "diff.patch").exists():
                try:
                    collect(folder, meta["base_commit"])
                except Exception:
                    pass


def _record_session(folder, profile, expected, *, strict=True):
    """Remember the worker's OpenCode session; a continued run must reopen the same one.

    The recorded session is never replaced by a different one: on a mismatch the expected id
    stays recorded and (strict) the run stops with a diagnosis.
    """
    if profile.get("harness") != "opencode":
        return None
    sid = harnesses.session_id(folder / "worker.log")
    if expected:
        if sid == expected or not strict:
            return sid if sid == expected else None
        store.update(folder, observed_session_id=sid)
        if sid is None:
            raise SessionUnconfirmed(f"Continued run reported no session; expected {expected}")
        raise SessionMismatch(f"Continued run opened session {sid} instead of {expected}")
    if sid:
        store.update(folder, session_id=sid)
    return sid


def session_recorded(folder, session):
    """True when OpenCode's own store holds this session for this task's workspace (read from a copy)."""
    import shutil
    import sqlite3
    import tempfile
    db = folder / "worker-home/.local/share/opencode/opencode.db"
    if not session or not db.is_file():
        return False
    with tempfile.TemporaryDirectory() as temp:
        for suffix in ("", "-wal", "-shm"):
            if Path(str(db) + suffix).exists():
                shutil.copy2(str(db) + suffix, Path(temp) / ("opencode.db" + suffix))
        try:
            con = sqlite3.connect(Path(temp) / "opencode.db")
            try:
                rows = con.execute("SELECT directory FROM session_v2 WHERE id = ?", (session,)).fetchall()
            finally:
                con.close()
        except sqlite3.Error:
            return False
    workspace = (folder / "workspace").resolve()
    return any(Path(row[0]).resolve() == workspace for row in rows)


STOP_REASONS = ((StopRequested, "requested"), (SessionUnconfirmed, "session_unconfirmed"),
                (SessionMismatch, "session_mismatch"),
                (ExplorationLimit, "exploration_limit"), (TimedOut, "time_budget"))


def _settle_stop(folder, meta, request, profile, cancel, exc, lease=None):
    """A worker stopped before finishing: never discard its work.

    A clean candidate patch is verified in a fresh clone of the base commit; if it passes it goes to
    review like any finished task. Otherwise the task becomes a checkpoint that the supervisor can
    continue (same session, optional note) or cancel. Only policy violations fail.
    """
    reason = next(name for kind, name in STOP_REASONS if isinstance(exc, kind))
    common = dict(stop_reason=reason, reason=str(exc), failure_phase="running", finished_at=store.stamp())
    store.event(folder, "stopped", stop_reason=reason, note=str(exc))
    changed, head = collect(folder, meta["base_commit"])
    forbidden = forbidden_paths(changed, request)
    committed = head != meta["base_commit"]
    facts = dict(changed_paths=changed, forbidden_paths=forbidden, worker_committed=committed,
                 empty_diff=not changed, patch_available=bool(changed), checks_passed=None)
    if forbidden or committed:
        return store.update(folder, status="failed", failure_code="policy_violation", **facts, **common)
    if not changed:
        return store.update(folder, status="checkpoint", failure_code=None, **facts, **common)
    store.update(folder, status="verifying", **facts)
    try:
        verification = verify_candidate(folder, meta, request, profile, cancel, lease=lease)
    except Cancelled as cancelled:
        return store.update(folder, status="cancelled", failure_code=None, **facts,
                            **dict(common, reason=str(cancelled), failure_phase="verifying"))
    store.event(folder, "verified", passed=verification["passed"], note=verification.get("note"))
    if verification["passed"] and not isinstance(exc, StopRequested):
        return store.update(folder, status="awaiting_review", checks_passed=True, checks=verification["checks"],
                            patch_sha256=verification["patch_sha256"], verified_clean_clone=True,
                            verification=verification, failure_code=None, **dict(common, failure_phase=None))
    # A requested checkpoint stays resumable even with a green patch: the supervisor stopped the worker
    # to add context. It can still be reviewed as is, because the verified bytes are recorded.
    verified = {"patch_sha256": verification["patch_sha256"], "checks_passed": True,
                "verified_clean_clone": True} if verification["passed"] else {}
    return store.update(folder, status="checkpoint", failure_code=None, verification=verification,
                        **common, **verified)


def _settle_finished(folder, meta, request, profile, cancel, lease=None):
    """A worker finished and its checks passed in its workspace: verify the bytes in a clean clone.

    Every patch that reaches review has passed setup and checks applied to a fresh clone of the
    base commit, so nothing left only in the worker's workspace can make it look green. If the
    clean clone disagrees, the work is kept as a checkpoint with the verification as diagnosis.
    """
    store.update(folder, status="verifying")
    verification = verify_candidate(folder, meta, request, profile, cancel, lease=lease)
    store.event(folder, "verified", passed=verification["passed"], note=verification.get("note"))
    if verification["passed"]:
        return store.update(folder, status="awaiting_review", checks_passed=True,
                            patch_sha256=verification["patch_sha256"], verified_clean_clone=True,
                            verification=verification, finished_at=store.stamp())
    return store.update(folder, status="checkpoint", checks_passed=False, verified_clean_clone=False,
                        verification=verification, stop_reason="clean_clone_failed",
                        reason=verification.get("note") or "The candidate did not pass in a clean clone",
                        failure_phase="verifying", finished_at=store.stamp())


def verify_candidate(folder, meta, request, profile, cancel, lease=None):
    """Apply the saved patch to a fresh clone of the base commit and run setup and checks once.

    The verified bytes are the bytes that can be approved: if a check changes the tree, the
    candidate is not verified.
    """
    import shutil
    patch_path = folder / "diff.patch"
    digest = sha256_file(patch_path)
    target = folder / "verify"
    shutil.rmtree(target, ignore_errors=True)
    result = {"passed": False, "patch_sha256": digest, "checks": [], "setup": [], "folder": str(target), "note": None}
    budget = profile.get("check_timeout_s", 300)
    env = harnesses.environment(folder / "worker-home")
    try:
        git(folder, "clone", "--quiet", "--no-local", "--no-hardlinks", meta["source_repo"], str(target))
        git(target, "checkout", "--quiet", "--detach", meta["base_commit"])
        for i, setup in enumerate(request["setup"]):
            logfile = folder / f"verify-setup-{i}.log"
            rc = execute(["/bin/sh", "-c", setup], str(target), env, logfile, budget, cancel, profile["max_log_bytes"], lease=lease)
            result["setup"].append({"command": setup, "returncode": rc, "log": str(logfile)})
            if rc:
                result["note"] = f"Setup step {i + 1} exited with code {rc} in the clean clone"
                return result
        if request["setup"]:
            exclude_setup_outputs(target)
        if patch_path.stat().st_size:  # an allowed empty patch has nothing to apply
            git(target, "apply", "--check", str(patch_path))
            git(target, "apply", str(patch_path))
        for i, check in enumerate(request["checks"]):
            logfile = folder / f"verify-check-{i}.log"
            try:
                rc = execute(["/bin/sh", "-c", check], str(target), env, logfile, budget, cancel, profile["max_log_bytes"], lease=lease)
            except TimedOut:
                rc = None
            result["checks"].append({"command": check, "returncode": rc, "log": str(logfile)})
        git(target, "add", "-N", "--all", "--", ".")
        after = git(target, "diff", "--binary", meta["base_commit"], "--", ".")
        if after != patch_path.read_bytes():
            result["note"] = "A check changed the candidate; the verified tree differs from the patch"
        elif any(c["returncode"] for c in result["checks"]) or any(c["returncode"] is None for c in result["checks"]):
            failing = [c["command"] for c in result["checks"] if c["returncode"] != 0]
            result["note"] = "Checks failed or timed out on the candidate: " + "; ".join(failing)
        else:
            result["passed"] = True
    except Cancelled:
        raise
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        result["note"] = f"Verification could not run: {exc}"
    return result


def request_checkpoint(task_id, root=None):
    """Ask a running worker to stop at its next safe boundary and keep its work."""
    folder = task_dir(task_id, root)
    meta = status(task_id, root)
    if meta["status"] in TERMINAL:
        raise ValueError(f"Task is already {meta['status']}")
    (folder / "checkpoint").touch()
    store.event(folder, "checkpoint_requested")
    return status(task_id, root)


def continue_task(task_id, note=None, root=None, *, background=True, enqueue=False, author="supervisor"):
    """Resume a stopped task in the same workspace and worker session, with an optional note."""
    root = Path(root or config.state_root()).resolve()
    folder = task_dir(task_id, root)
    with store.lock(folder / "task.lock"):
        meta = status(task_id, root)
        if meta["status"] not in RESUMABLE:
            raise ValueError("Only a task in checkpoint or needs_input can be continued")
        if meta["status"] == "needs_input" and not (note or "").strip():
            raise ValueError("Answer the worker's questions with --note")
        profile = store.read(folder / "profile.json")
        session = meta.get("session_id")
        if not (folder / "workspace").is_dir():
            raise ValueError("The task workspace is gone; submit a new task")
        if profile.get("harness") == "opencode":
            if not session_recorded(folder, session):
                raise ValueError("No resumable worker session was recorded for this task and workspace")
        elif profile.get("harness") != "command":
            raise ValueError("Continuing is supported for OpenCode workers only")
        for name in ("checkpoint", "cancel"):
            (folder / name).unlink(missing_ok=True)
        entry = {"at": store.stamp(), "author": author, "note": (note or "").strip() or None,
                 "from_status": meta["status"], "attempt_next": len(meta.get("attempts", [])) + 1}
        guidance = meta.get("guidance", []) + [entry]
        store.event(folder, "guidance", **entry)
        cleared = dict.fromkeys(("failure_code", "failure_phase", "reason", "finished_at", "stop_reason",
                                 "verification", "verified_clean_clone", "checks_passed", "questions",
                                 "summary", "patch_sha256", "result_status"))
        store.update(folder, status="queued", finalized=False, guidance=guidance,
                     continuation={"session": session, "note": entry["note"],
                                   "reason": meta["status"]}, **cleared)
        _dispatch(folder, task_id, root, meta.get("experimental", False),
                  background=background, enqueue=enqueue, locked=True)
    return status(task_id, root)


def total_usage(attempts):
    measured = [a["usage"] for a in attempts if a.get("usage", {}).get("availability") in ("parsed", "estimated", "partial")]
    complete = len(measured) == len(attempts) and bool(attempts) and all(u["availability"] == "parsed" for u in measured)
    return {"scope": "local_worker", "availability": "parsed" if complete else ("partial" if measured else "unavailable"),
            "input_tokens": sum(u.get("observed_input_tokens", u.get("input_tokens") or 0) for u in measured) if complete else None,
            "output_tokens": sum(u.get("observed_output_tokens", u.get("output_tokens") or 0) for u in measured) if complete else None,
            "observed_input_tokens": sum(u.get("observed_input_tokens", u.get("input_tokens") or 0) for u in measured) if measured else None,
            "observed_output_tokens": sum(u.get("observed_output_tokens", u.get("output_tokens") or 0) for u in measured) if measured else None,
            "attempts_measured": len(measured), "attempts_total": len(attempts)}


def final_response(folder, requested_review=()):
    text = (folder / "worker.log").read_text(errors="replace") if (folder / "worker.log").exists() else ""
    candidates = []
    for line in text.splitlines():
        candidates.append(line)
        try:
            value = json.loads(line)
            candidates.extend(s for s in (value.get("result"), (value.get("part") or {}).get("text")) if isinstance(s, str))
        except (ValueError, AttributeError):
            pass
    for value in reversed(candidates):
        for line in value.splitlines():
            if line.startswith("OWEN_RESULT "):
                try:
                    final = json.loads(line[len("OWEN_RESULT "):])
                    if not isinstance(final, dict) or not isinstance(final.get("summary"), str):
                        continue
                    questions = validate_lines(final.get("questions"), "questions")
                    try:
                        review_checks = validate_lines(final.get("review_checks", []), "review_checks")
                    except ValueError:
                        review_checks = []
                    return {"summary": final["summary"], "questions": questions, "report_available": True,
                            "review_checks": list(dict.fromkeys([*requested_review, *review_checks]))}
                except ValueError:
                    pass
    return {"summary": None, "questions": None, "report_available": False, "review_checks": list(requested_review)}


def status(task_id, root=None):
    folder = task_dir(task_id, root)
    meta = store.read(folder / "task.json")
    attributed = frontier.load(folder)
    if attributed:
        meta["supervisor_usage"] = attributed
    if not meta.get("finalized") and meta.get("worker_pid"):
        try:
            os.kill(meta["worker_pid"], 0)
        except ProcessLookupError:
            return dict(meta, status="interrupted", reason="Worker is no longer running")
        except PermissionError:
            pass
        if meta["status"] in TERMINAL:
            return dict(meta, status="finalizing", result_status=meta["status"])
    return meta


def cancel(task_id, root=None):
    folder = task_dir(task_id, root)
    (folder / "cancel").touch()
    return status(task_id, root)


def review(task_id, decision, note, root=None, *, checks_verified=False):
    folder = task_dir(task_id, root)
    with store.lock(folder / "task.lock"):
        meta = status(task_id, root)
        verified_checkpoint = (meta["status"] == "checkpoint" and meta.get("verified_clean_clone")
                               and meta.get("patch_sha256"))
        if meta["status"] != "awaiting_review" and not verified_checkpoint:
            raise ValueError("Only a completed task awaiting review, or a checkpoint whose patch passed "
                             "verification, can be approved or rejected")
        _same_patch(folder, meta)
        approve = decision == "approve"
        manual_checks = bool(meta.get("review_checks"))
        if approve and manual_checks and (not checks_verified or not note.strip()):
            raise ValueError("Complete the independent review checks and approve with --checks-verified and a review note")
        meta = store.update(folder, status="approved" if approve else "rejected",
                            approved=approve, review_note=note, review_checks_verified=manual_checks and approve,
                            reviewed_at=store.stamp())
    _attribute(meta, root)
    return status(task_id, root)


def _same_patch(folder, meta):
    """The patch reviewed and applied must be the bytes that passed the checks."""
    expected = meta.get("patch_sha256")
    if expected and sha256_file(folder / "diff.patch") != expected:
        raise ValueError("The patch differs from the verified candidate; do not review or apply it")


def _attribute(meta, root):
    frontier.refresh([meta], lambda tid: task_dir(tid, root))


def apply(task_id, root=None):
    folder = task_dir(task_id, root)
    with store.lock(folder / "task.lock"):
        meta = status(task_id, root)
        if meta["status"] != "approved":
            raise ValueError("Review and approve the task before applying its patch")
        repo = meta["source_repo"]
        if git(repo, "status", "--porcelain").strip():
            raise ValueError("Source changed since submission; review and rebase the patch first")
        head = git(repo, "rev-parse", "HEAD").decode().strip()
        moved = head != meta["base_commit"]
        if moved and not _is_ancestor(repo, meta["base_commit"], head):
            raise ValueError("Source changed since submission; review and rebase the patch first")
        _same_patch(folder, meta)
        if not (folder / "diff.patch").read_bytes():
            return dict(meta, applied=False, apply_note="No changes")
        if moved:
            # The source repository moved on since submission. Deliver the patch when it still
            # applies to the current HEAD without conflicts; nothing changes if it does not.
            try:
                git(repo, "apply", "--check", str(folder / "diff.patch"))
            except RuntimeError as exc:
                raise ValueError("The patch no longer applies cleanly to the current source HEAD "
                                 "(it moved past the task's base commit); rebase the patch first") from exc
        else:
            git(repo, "apply", "--check", str(folder / "diff.patch"))
        git(repo, "apply", str(folder / "diff.patch"))
        meta = store.update(folder, applied=True, applied_at=store.stamp(),
                            **({"applied_onto": head} if moved else {}))
    _attribute(meta, root)
    return status(task_id, root)


def _is_ancestor(repo, old, new):
    try:
        git(repo, "merge-base", "--is-ancestor", old, new)
        return True
    except RuntimeError:
        return False


def adopt(candidate, production=None):
    target = Path(production or config.production_config()).resolve()
    with store.lock(target.parent / "profile.lock"):
        return _adopt(candidate, production)


def _adopt(candidate, production=None):
    candidate = Path(candidate).resolve()
    target = Path(production or config.production_config()).resolve()
    resolved = config.resolve(config=candidate)
    if resolved["harness"] == "command":
        raise ValueError("Test command profiles cannot become production")
    # Read before saving the previous version, including during rollback.
    data = candidate.read_text()
    import re
    import tomllib
    parsed = tomllib.loads(data)
    if not parsed.get("profiles", {}).get(parsed.get("default"), {}).get("external_url"):
        catalog = Path(parsed.get("catalog", "models.toml"))
        if not catalog.is_absolute():
            catalog = candidate.parent / catalog
        catalog_line = "catalog = " + json.dumps(str(catalog.resolve()))
        if re.search(r"^catalog\s*=", data, re.M):
            data = re.sub(r"^catalog\s*=.*$", lambda _: catalog_line, data, count=1, flags=re.M)
        else:
            data = catalog_line + "\n" + data
    previous = target.with_suffix(".previous.toml")
    if target.exists():
        previous.write_bytes(target.read_bytes())
    temp = target.with_suffix(".next.toml")
    temp.write_text(data)
    os.replace(temp, target)
    return {"profile": resolved["name"], "config": str(target), "rollback": str(previous)}
