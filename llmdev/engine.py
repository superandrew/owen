import fnmatch
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from . import config, frontier, harnesses, runtimes, store, resources, queue, __version__
from .process import execute, Cancelled, ExplorationLimit, TimedOut, stop_group

TERMINAL = {"needs_input", "awaiting_review", "approved", "rejected", "failed", "cancelled"}
SCHEMA = 1


def git(repo, *args):
    p = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    if p.returncode:
        raise RuntimeError(p.stderr.decode(errors="replace").strip() or "Git operation failed")
    return p.stdout


def validate(request):
    if not isinstance(request, dict) or not isinstance(request.get("goal"), str) or not request["goal"].strip():
        raise ValueError("Request needs a nonempty goal")
    unknown = set(request) - {"goal", "acceptance", "checks", "setup", "allowed_paths", "protected_paths", "context",
                              "allow_empty"}
    if unknown:
        raise ValueError("Unknown request fields: " + ", ".join(sorted(unknown)))
    checks = request.get("checks")
    if not isinstance(checks, list) or not checks or any(not isinstance(s, str) or not s.strip() for s in checks):
        raise ValueError("Request needs nonempty acceptance check commands")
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
    setup = request.get("setup", [])
    if not isinstance(setup, list) or any(not isinstance(s,str) or not s.strip() for s in setup):
        raise ValueError("setup must contain nonempty commands")
    request["setup"] = setup
    return request


def configure_project(repo, checks, setup=None):
    repo = Path(repo).expanduser().resolve()
    settings = validate({"goal": "project defaults", "checks": checks, "setup": setup or []})
    settings.pop("goal")
    store.atomic(config.project_path(repo), settings)
    return {"repository": str(repo), "stored_outside_project": True}


def task_dir(task_id, root=None):
    if not isinstance(task_id, str) or len(task_id) != 32 or any(c not in "0123456789abcdef" for c in task_id):
        raise ValueError("Invalid task identifier")
    return Path(root or config.state_root()) / "tasks" / task_id


def build_identity():
    if config.CODE_ROOT.is_file():
        return hashlib.sha256(config.CODE_ROOT.read_bytes()).hexdigest()
    digest = hashlib.sha256()
    for path in sorted((config.CODE_ROOT / "llmdev").glob("*.py")):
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
    if background:
        with (folder / "engine.log").open("ab") as log:
            env = os.environ.copy()
            env["PYTHONPATH"] = str(config.CODE_ROOT)

            def launch():
                return subprocess.Popen([sys.executable, "-B", "-m", "llmdev.cli", "_work", task_id,
                                         "--state", str(root)], env=env, stdin=subprocess.DEVNULL,
                                        stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

            try:
                with store.lock(folder / "task.lock"):
                    proc = queue.enqueue(resources.path(), task_id, meta["experimental"], launch)
                    store.update(folder, worker_pid=proc.pid)
            except Exception as exc:
                store.update(folder, status="failed", reason=str(exc), finished_at=store.stamp(), finalized=True)
                raise
    elif enqueue:
        try:
            queue.enqueue(resources.path(), task_id, meta["experimental"])
        except Exception as exc:
            store.update(folder, status="failed", reason=str(exc), finished_at=store.stamp(), finalized=True)
            raise
    return meta


def prompt_for(request):
    return ("Complete the software task described below. Read this repository and its instructions. "
            "Choose and implement the solution and meaningful tests yourself. "
            "Do not submit Owen tasks recursively, commit, change Git configuration, weaken existing checks, "
            "or edit protected paths. Work only in this workspace. Do not install or update global tools "
            "or download model weights; keep any task dependencies project-local. "
            "If a necessary requirement or prerequisite for verification is missing, "
            "stop and state the specific question in your final response. "
            "End the final response with one line starting LLMDEV_RESULT followed by a JSON object "
            "with summary (text) and questions (list of text). This is reporting metadata, not source code. "
            "Run the acceptance checks. Report what changed, verification, limitations, and any question.\n\n"
            + json.dumps(request, ensure_ascii=False, indent=2))


def collect(folder, base):
    workspace = folder / "workspace"
    git(workspace, "add", "-N", "--all", "--", ".")
    diff = git(workspace, "diff", "--binary", base, "--", ".")
    paths = git(workspace, "diff", "--name-only", "-z", base, "--", ".").decode().split("\0")
    head = git(workspace, "rev-parse", "HEAD").decode().strip()
    (folder / "diff.patch").write_bytes(diff)
    return [s for s in paths if s], head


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
        proc = None
        handle = None
        owner = None
        old_token = os.environ.get("LLMDEV_RESOURCE_TOKEN")
        old_lock = os.environ.get("LLMDEV_RESOURCE_LOCK")
        waiting_since = time.monotonic()
        started = None
        try:
            store.update(folder, status="waiting_for_resource", worker_pid=os.getpid())
            resource = resources.path()
            handle = queue.acquire(resource, task_id, meta.get("experimental", False), cancel)
            owner = resources.claim(meta["goal"][:100])
            os.environ["LLMDEV_RESOURCE_TOKEN"] = owner["token"]
            os.environ["LLMDEV_RESOURCE_LOCK"] = str(resource)
            store.update(folder, status="preparing", queue_s=round(time.monotonic()-waiting_since, 3))
            workspace = folder / "workspace"
            git(folder, "clone", "--quiet", "--no-local", "--no-hardlinks",
                meta["source_repo"], str(workspace))
            git(workspace, "checkout", "--quiet", "--detach", meta["base_commit"])
            home = folder / "worker-home"
            home.mkdir(exist_ok=True)
            setup_logs = []
            for i, setup in enumerate(request["setup"]):
                logfile = folder / f"setup-{i}.log"
                setup_logs.append(str(logfile))
                store.update(folder, artifacts=dict(meta["artifacts"], setup_logs=setup_logs))
                rc = execute(["/bin/sh", "-c", setup], str(workspace), harnesses.environment(home),
                             logfile, min(300, profile["timeout_s"]), cancel,
                             profile["max_log_bytes"])
                if rc:
                    return store.update(folder, status="failed", failure_code="setup_failed",
                                        failure_phase="preparing", reason=f"Project setup step {i + 1} exited with code {rc}",
                                        finished_at=store.stamp())
            identity = harnesses.identity(profile, folder)
            opencode_version = identity.get("tools", {}).get("opencode", {}).get("version")
            store.update(folder, tool_identity=identity, status="starting_model")
            proc = runtimes.start(profile, folder, cancel)
            store.update(folder, server_reused=proc is None, machine_before=machine_snapshot())
            for attempt in range(1, profile["max_attempts"] + 1):
                if cancel():
                    raise Cancelled("Task cancelled")
                store.update(folder, status="running")
                store.event(folder, "attempt_started", attempt=attempt)
                started = time.monotonic()
                meta = store.read(folder / "task.json")
                attempts = meta["attempts"] + [{"attempt": attempt, "status": "running", "started_at": store.stamp(),
                                               "usage": {"availability": "unavailable"}}]
                store.update(folder, attempts=attempts)
                (folder / "worker.log").unlink(missing_ok=True)
                prompt = prompt_for(request)
                if run_harness is None:
                    def has_changes():
                        return bool(git(workspace, "status", "--porcelain", "--untracked-files=all").strip())

                    code, usage = harnesses.run(profile, prompt, folder, cancel,
                                                has_changes=None if request.get("allow_empty") else has_changes,
                                                opencode_version=opencode_version)
                else:
                    code, usage = run_harness(profile, prompt, folder, cancel)
                changed, head = collect(folder, meta["base_commit"])
                forbidden = forbidden_paths(changed, request)
                final = final_response(folder)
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
                    remaining = profile["timeout_s"] - (time.monotonic() - started)
                    if remaining <= 0:
                        raise TimedOut("Attempt wall time budget exceeded")
                    rc = execute(["/bin/sh", "-c", check], str(workspace), harnesses.environment(folder / "worker-home"),
                                 logfile, min(300, remaining), cancel, profile["max_log_bytes"])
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
                final = final_response(folder)
                store.update(folder, **final)
                if final.get("questions"):
                    return store.update(folder, status="needs_input", finished_at=store.stamp())
                if (not changed and not request.get("allow_empty", False) and head == meta["base_commit"]
                        and (valid or code or attempt == profile["max_attempts"])):
                    return store.update(folder, status="failed", checks_passed=valid, failure_code="no_changes",
                                        failure_phase="checking",
                                        reason="No changes produced for a task that requires a patch",
                                        finished_at=store.stamp())
                if valid:
                    return store.update(folder, status="awaiting_review", checks_passed=True, finished_at=store.stamp())
                if code or forbidden or head != meta["base_commit"]:
                    break
                # Retry only on validation failure, with the original goal, no dictated solution.
                request = dict(request, previous_check_failures=[c["command"] for c in checks if c["returncode"]])
            return store.update(folder, status="failed", checks_passed=False, reason="acceptance_or_policy_failed",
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
                attempts[-1].update(status="cancelled" if cancelled else "interrupted", error=str(exc),
                                    usage=usage, duration_s=round(time.monotonic()-started, 3))
            if isinstance(exc, TimedOut):
                details["failure_code"] = "timeout"
            elif isinstance(exc, ExplorationLimit):
                details["failure_code"] = "exploration_limit"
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
                        if changed and isinstance(exc, TimedOut):
                            details["failure_code"] = "timeout_with_patch"
                elif latest["status"] == "waiting_for_resource":
                    details.update(queue_s=round(time.monotonic()-waiting_since, 3), patch_available=False,
                                   empty_diff=True, changed_paths=[])
            return store.update(folder, status="cancelled" if cancelled else "failed", reason=str(exc),
                                attempts=attempts, usage=total_usage(attempts), finished_at=store.stamp(), **details)
        finally:
            if proc is not None:
                stop_group(proc)
            if owner is not None:
                resources.release(owner)
            if handle is not None:
                handle.close()
            for key, previous in (("LLMDEV_RESOURCE_TOKEN", old_token), ("LLMDEV_RESOURCE_LOCK", old_lock)):
                if previous is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = previous
            workspace = folder / "workspace"
            if workspace.exists() and not (folder / "diff.patch").exists():
                try:
                    collect(folder, meta["base_commit"])
                except Exception:
                    pass


def total_usage(attempts):
    measured = [a["usage"] for a in attempts if a.get("usage", {}).get("availability") in ("parsed", "estimated", "partial")]
    complete = len(measured) == len(attempts) and bool(attempts) and all(u["availability"] == "parsed" for u in measured)
    return {"scope": "local_worker", "availability": "parsed" if complete else ("partial" if measured else "unavailable"),
            "input_tokens": sum(u.get("observed_input_tokens", u.get("input_tokens") or 0) for u in measured) if complete else None,
            "output_tokens": sum(u.get("observed_output_tokens", u.get("output_tokens") or 0) for u in measured) if complete else None,
            "observed_input_tokens": sum(u.get("observed_input_tokens", u.get("input_tokens") or 0) for u in measured) if measured else None,
            "observed_output_tokens": sum(u.get("observed_output_tokens", u.get("output_tokens") or 0) for u in measured) if measured else None,
            "attempts_measured": len(measured), "attempts_total": len(attempts)}


def final_response(folder):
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
            if line.startswith("LLMDEV_RESULT "):
                try:
                    final = json.loads(line[len("LLMDEV_RESULT "):])
                    if isinstance(final.get("summary"), str) and isinstance(final.get("questions"), list) and all(isinstance(q,str) for q in final["questions"]):
                        return {"summary": final["summary"], "questions": final["questions"], "report_available": True}
                except ValueError:
                    pass
    return {"summary": None, "questions": None, "report_available": False}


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


def review(task_id, decision, note, root=None):
    folder = task_dir(task_id, root)
    with store.lock(folder / "task.lock"):
        meta = status(task_id, root)
        if meta["status"] != "awaiting_review":
            raise ValueError("Only a completed task awaiting review can be approved or rejected")
        meta = store.update(folder, status="approved" if decision == "approve" else "rejected",
                            approved=decision == "approve", review_note=note,
                            reviewed_at=store.stamp())
    _attribute(meta, root)
    return status(task_id, root)


def _attribute(meta, root):
    frontier.refresh([meta], lambda tid: task_dir(tid, root))


def apply(task_id, root=None):
    folder = task_dir(task_id, root)
    with store.lock(folder / "task.lock"):
        meta = status(task_id, root)
        if meta["status"] != "approved":
            raise ValueError("Review and approve the task before applying its patch")
        repo = meta["source_repo"]
        if git(repo, "rev-parse", "HEAD").decode().strip() != meta["base_commit"] or git(repo, "status", "--porcelain").strip():
            raise ValueError("Source changed since submission; review and rebase the patch first")
        if not (folder / "diff.patch").read_bytes():
            return dict(meta, applied=False, apply_note="No changes")
        git(repo, "apply", "--check", str(folder / "diff.patch"))
        git(repo, "apply", str(folder / "diff.patch"))
        meta = store.update(folder, applied=True, applied_at=store.stamp())
    _attribute(meta, root)
    return status(task_id, root)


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
