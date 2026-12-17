import argparse
import json
from pathlib import Path
import sys
import time

from . import config, engine, harnesses, monitor, runtimes, sandbox, store


HELP = """Owen: local engine that carries out software tasks and returns a patch for review

usage: owen <command> [options]           owen <command> -h for its options

One command, from request to verdict
  owen run --repo . --goal "Fix the crash" --check "python3 -m pytest"
  It submits, waits and prints a compact verdict; --full prints the status JSON instead.
  Run never approves or applies. Already submitted? owen wait TASK waits for that id.
  At awaiting_review: owen review TASK --decision approve --note "why" records the review.

Follow the work
  list [--watch]      tasks, newest last, with optional live refresh
  watch [TASK]        live view (default: the task at work, then waiting tasks)
  stats               all tasks: time, outcome, local and frontier tokens

TASK is the full id or its first characters; status, wait and events default to the newest task

Tasks
  submit              start a task in the background (--repo, --goal/--check or --request)
  run                 run a task, wait and print the compact verdict (--goal/--check or --request)
  status [TASK]       task state as JSON
  wait [TASK]         wait until the task ends
  events [TASK]       the task's event log
  cancel TASK         stop a task and end it
  checkpoint TASK     ask a running task to stop at its next safe point and keep its work
  continue TASK       resume a checkpoint or needs_input task in the same session (--note)
  review TASK         approve or reject the patch (--decision, --note)
  apply TASK          apply an approved patch to the source repository

Setup
  contract            the public JSON contract
  doctor              installed tools and the selected profile
  profiles            the selected execution profile
  configure-project   setup or acceptance checks for a repository (--repo, --setup, --check)
  adopt / rollback    change or restore the production profile

Global option: --state DIR  use a separate task directory
"""


def request_from_args(args):
    """Build the request from --request or from the field options; the two forms cannot be mixed."""
    given = [flag for flag in ("--goal", "--acceptance", "--context", "--check")
             if getattr(args, flag[2:].replace("-", "_")) is not None]
    if args.request:
        if given:
            raise ValueError("Use either --request FILE or " + " / ".join(given) + ", not both")
        return json.loads(Path(args.request).read_text())
    if not given:
        raise ValueError("Supply the request with --goal/--acceptance/--context/--check or --request FILE")
    if args.goal is None:
        raise ValueError("Request needs a nonempty goal")
    request = {"goal": args.goal}
    if args.acceptance is not None:
        request["acceptance"] = args.acceptance
    if args.context is not None:
        request["context"] = args.context
    if args.check:
        request["checks"] = args.check
    return request


def _review_command(result):
    """The review command the verdict suggests; --checks-verified only when checks remain."""
    verified = " --checks-verified" if result.get("review_checks") else ""
    return f'owen review {result.get("id")} --decision approve{verified} --note "why this is ready"'


def _diff_summary(path):
    """Where the exact diff is and its hash; the bytes as they lie after the run."""
    summary = {"path": path}
    file = Path(path) if path else None
    if file is not None and file.is_file():
        summary["bytes"] = file.stat().st_size
        summary["sha256"] = engine.sha256_file(file)
    return summary


def _look_at(artifacts, checks):
    """The logs to read when the run did not end in a reviewable patch, most specific first."""
    paths = list(artifacts.get("setup_logs") or [])
    paths.extend(row["log"] for row in checks.get("results") or [] if row.get("log"))
    paths.extend(artifacts[key] for key in ("log", "events") if artifacts.get(key))
    return paths


def _next_command(result):
    task, status = result.get("id"), result.get("status")
    if status == "awaiting_review":
        return _review_command(result) + f"; owen apply {task} applies the approved patch"
    if status == "checkpoint":
        if result.get("verified_clean_clone"):
            return (f'owen continue {task} --note "guidance" to resume, or review the verified patch: '
                    + _review_command(result))
        return (f'owen continue {task} --note "guidance" to resume in the same session, '
                f"or owen cancel {task} to end it")
    if status == "needs_input":
        return f"owen continue {task} --note \"answer the worker's questions\""
    if status == "approved":
        return f"owen apply {task} applies the approved patch"
    if status == "rejected":
        return "The task was rejected; nothing to apply"
    return f"Read look_at and the reason above; owen status {task} has the full state"


def verdict(result):
    """The compact end-of-run summary: what happened, where the evidence is and the next command.

    It replaces the full status JSON as the default output of run; --full keeps that JSON.
    The worker's own account is attributed to the worker. Nothing here approves or applies.
    """
    out = {"id": result.get("id"), "status": result.get("status")}
    for key in ("stop_reason", "failure_code", "failure_phase", "reason"):
        if result.get(key) is not None:
            out[key] = result[key]
    out["changed"] = result.get("changed_paths") or []
    artifacts = result.get("artifacts") or {}
    out["diff"] = _diff_summary(artifacts.get("patch"))
    verification = result.get("verification")
    if isinstance(verification, dict) and verification.get("checks") is not None:
        checks = {"where": "clean_clone", "passed": verification.get("passed"),
                  "results": verification["checks"]}
        if verification.get("note"):
            checks["note"] = verification["note"]
        out["verified_clean_clone"] = bool(result.get("verified_clean_clone"))
    else:
        checks = {"where": "workspace" if result.get("checks") else None,
                  "passed": result.get("checks_passed")}
        if result.get("checks"):
            checks["results"] = result["checks"]
    out["checks"] = checks
    out["review_checks"] = result.get("review_checks") or []
    out["worker_report"] = {"summary": result.get("summary"),
                            "questions": result.get("questions") or [],
                            "source": "the worker's own account; not independently verified"}
    if out["status"] not in ("awaiting_review", "approved", "rejected"):
        out["look_at"] = _look_at(artifacts, checks)
    out["next"] = _next_command(result)
    return out


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(HELP, end="")
        return 0
    p = argparse.ArgumentParser(prog="owen", description="Owen: local software execution engine")
    p.add_argument("--state", help="Separate task/artifact directory")
    sub = p.add_subparsers(dest="action", required=True)
    for name in ("run", "submit"):
        q = sub.add_parser(name, formatter_class=argparse.RawDescriptionHelpFormatter,
                           epilog=('example: owen submit --repo . --goal "Fix the crash" --check "python3 -m pytest", '
                                   "then owen wait TASK to reach review") if name == "submit" else
                                  ('example: owen run --repo . --goal "Fix the crash" --check "python3 -m pytest" '
                                   "-- submits, waits and prints the compact verdict; --full prints the status JSON"))
        q.add_argument("--repo", required=True)
        q.add_argument("--request", help="JSON file with the request; cannot be mixed with the field options below")
        q.add_argument("--goal", help="Goal of the task (request field \"goal\")")
        q.add_argument("--acceptance", help="Observable acceptance outcomes (request field \"acceptance\")")
        q.add_argument("--context", help="Optional background for the worker (request field \"context\")")
        q.add_argument("--check", action="append", help="Acceptance check command; repeat for several checks")
        q.add_argument("--profile")
        q.add_argument("--profile-file", help="Explicit experimental profile; does not change production")
        q.add_argument("--details", action="store_true", help="Include full measurement records")
        if name == "run":
            q.add_argument("--full", action="store_true",
                           help="Print the full status JSON instead of the compact verdict")
    for name in ("status", "wait", "cancel", "events", "apply", "_work"):
        q = sub.add_parser(name)
        # Read-only commands default to the newest task; commands that act need it named.
        q.add_argument("task", nargs="?" if name in ("status", "wait", "events") else None)
        if name == "_work":
            q.add_argument("--state", dest="worker_state")
        if name in ("status", "wait"):
            q.add_argument("--details", action="store_true", help="Include full measurement records")
        if name == "wait":
            q.add_argument("--timeout", type=int, default=1800)
    q = sub.add_parser("_runtime_watch", help=argparse.SUPPRESS)
    q.add_argument("directory")
    q = sub.add_parser("watch", help="Live view of a task (default: the newest active one)")
    q.add_argument("task", nargs="?")
    q.add_argument("--once", action="store_true", help="Print one frame and exit")
    q.add_argument("--interval", type=float, default=3.0)
    q = sub.add_parser("list", help="Tasks, newest last: when, id, state, repo, goal")
    q.add_argument("--watch", action="store_true", help="Refresh every 3 seconds until interrupted")
    q = sub.add_parser("stats", help="Table of all tasks with time, outcome and local tokens")
    q.add_argument("--json", action="store_true")
    q = sub.add_parser("checkpoint", help="Stop a running task at its next safe point, keeping its work")
    q.add_argument("task")
    q = sub.add_parser("continue", help="Resume a checkpoint or needs_input task in the same worker session")
    q.add_argument("task")
    q.add_argument("--note", help="Guidance or answer for the worker; recorded with the task")
    q = sub.add_parser("review")
    q.add_argument("task")
    q.add_argument("--decision", choices=("approve", "reject"), required=True)
    q.add_argument("--note", required=True)
    q.add_argument("--checks-verified", action="store_true", help="Confirm the independent review checks")
    q = sub.add_parser("configure-project")
    q.add_argument("--repo", required=True)
    q.add_argument("--check", action="append")
    q.add_argument("--setup", action="append")
    sub.add_parser("contract")
    sub.add_parser("doctor")
    sub.add_parser("profiles")
    q = sub.add_parser("adopt")
    q.add_argument("candidate")
    q = sub.add_parser("rollback")
    if not argv[0].startswith("-") and argv[0] not in sub.choices:
        print(f"owen: unknown command '{argv[0]}'. Run owen alone to see the commands.", file=sys.stderr)
        return 2
    args = p.parse_args(argv)
    try:
        if getattr(args, "task", None) is not None and args.action != "_work":
            args.task = monitor.resolve(args.task, args.state)
        elif args.action in ("status", "wait", "events"):
            args.task = monitor.newest(args.state)
        if args.action == "list":
            if args.watch:
                return monitor.watch_list(args.state)
            print(monitor.render_list(args.state))
            return 0
        if args.action == "watch":
            return monitor.watch(args.task, args.state, args.interval, args.once)
        if args.action == "stats":
            data = monitor.stats(args.state)
            print(json.dumps(data, ensure_ascii=False) if args.json else monitor.render_stats(data))
            return 0
        if args.action == "configure-project":
            result = engine.configure_project(args.repo, args.check, args.setup)
        elif args.action in ("run", "submit"):
            request = request_from_args(args)
            result = engine.submit(args.repo, request, args.profile, args.profile_file,
                                   args.state, background=args.action == "submit", enqueue=args.action == "run")
            if args.action == "run":
                result = engine.work(result["id"], args.state)
                if not args.full:
                    print(json.dumps(verdict(result), ensure_ascii=False))
                    return 1 if result.get("status") in ("failed", "cancelled", "interrupted") else 0
        elif args.action == "_work":
            result = engine.work(args.task, args.worker_state or args.state)
        elif args.action == "_runtime_watch":
            runtimes.supervise(args.directory)
            result = None
        elif args.action == "review":
            result = engine.review(args.task, args.decision, args.note, args.state,
                                   checks_verified=args.checks_verified)
        elif args.action == "checkpoint":
            result = engine.request_checkpoint(args.task, args.state)
        elif args.action == "continue":
            result = engine.continue_task(args.task, args.note, args.state)
        elif args.action in ("status", "cancel", "apply"):
            result = getattr(engine, args.action)(args.task, args.state)
        elif args.action == "wait":
            end = time.monotonic() + args.timeout
            while True:
                result = engine.status(args.task, args.state)
                if result["status"] in engine.TERMINAL or result["status"] == "interrupted":
                    break
                if time.monotonic() >= end:
                    result = dict(result, wait_timed_out=True)
                    break
                time.sleep(0.2)
        elif args.action == "events":
            path = engine.task_dir(args.task, args.state) / "events.jsonl"
            result = [json.loads(s) for s in path.read_text().splitlines()] if path.exists() else []
        elif args.action == "contract":
            result = {"schema": 1, "purpose": "Execute a software goal with local workers",
                      "request": {"goal": "required natural-language objective",
                                  "acceptance": "observable outcomes, not implementation",
                                  "context": "optional background needed to understand the task",
                                  "checks": "nonempty command list, or configured outside the project via configure-project",
                                  "review_checks": "optional independent checks for the reviewer, described in text",
                                  "allow_empty": "optional boolean for verification-only tasks; defaults to false",
                                  "setup": "optional explicit project setup commands",
                                  "allowed_paths": "optional repository-relative patterns",
                                  "protected_paths": "additional repository-relative patterns to protect; agent instructions are already protected"},
                      "flow": ["submit", "status/wait/events", "review", "apply"],
                      "verdict": "owen run ends with a compact JSON verdict instead of the status JSON: task id and status, files touched, diff path and sha256, each check's result in the clean-clone verification, review checks still needing manual verification, the worker's own report and the next command; a failure or checkpoint names the reason and the logs to read; --full prints the status JSON; nothing is approved or applied",
                      "stops": {
                          "principle": "A stop never discards work. Budgets end in review or in a resumable checkpoint, not in a failure.",
                          "time_budget": "At timeout_s the worker stops after its current model step (at most stop_grace_s later). A clean patch is verified once in a fresh clone of the base commit: if setup and checks pass and the tree is unchanged by them, the task goes to awaiting_review with stop_reason and verified_clean_clone; otherwise it becomes checkpoint.",
                          "exploration_threshold": "An event for the supervisor when the worker explored past exploration_timeout_s without changes. It does not stop the worker.",
                          "checkpoint": "Request with checkpoint TASK. The worker stops at its next safe point; workspace, patch and session are kept. A verified patch at a requested checkpoint can be reviewed as is, or the task continued.",
                          "continue": "continue TASK [--note TEXT] resumes the same worker session in the same workspace with a new time budget. The note is recorded in guidance with its author. needs_input requires a note that answers the questions.",
                          "finished": "A worker that finishes with green checks is verified the same way in a fresh clone before awaiting_review; if the clean clone disagrees the task becomes checkpoint with stop_reason clean_clone_failed. Files created by project setup are listed in setup_outputs and kept out of the patch.",
                          "local_correction": "With max_attempts = 2 in the execution profile, a delivered patch whose acceptance checks fail gets exactly one further attempt in a fresh worker session with the failing checks' relevant output, the same goal and rules, the same base commit and the remaining worker time budget. Cancel, a requested checkpoint, a policy violation, a setup or infrastructure error and an exhausted budget end without correction; only a check that ran and failed triggers it. The result carries local_correction; every attempt's patch, check logs and worker logs stay inspectable and only the final clean-clone-verified patch can reach review. The repository default profile keeps max_attempts = 1 and is unchanged.",
                          "session": "A continued run must reopen the recorded session; otherwise it stops as checkpoint with stop_reason session_mismatch or session_unconfirmed.",
                          "failures": "failed is reserved for setup failures, policy violations (forbidden paths, worker commits), check timeouts, failing checks after the worker reported completion, and infrastructure errors."
                      },
                      "delegation": {
                          "scope": "Group work around an outcome you can verify. If a necessary prerequisite cannot be staged, resolve it before submitting or split at that dependency.",
                          "brief": "Give Owen the observed behavior, the smallest useful reproduction, the desired outcome and what must stay intact. Leave implementation and tests to the worker.",
                          "verification": "Run a focused check on the prepared base. Give Owen a runnable check for feedback. Put independent or visual verification in review_checks and use doctor to identify available input capabilities.",
                          "retry": "Inspect the failure phase, logs and patch. Retry after a concrete improvement to evidence, setup, checks, scope or a demonstrated capability. If no such change is available, clarify the requirement or take over."
                      },
                      "scheduling": {
                          "queued": "Task accepted and pending dispatch",
                          "waiting_for_turn": "Owen runs up to max_concurrent_tasks tasks at once (one global limit from the active production profile, default one); this one waits for a free slot",
                          "order": "When a slot frees, the highest-priority waiting task starts: regular tasks go ahead of waiting experiments (tasks submitted with --profile-file), first-in first-out within each class. An experimental profile can never raise the limit.",
                          "machine": "Owen does not coordinate with other programs. Other heavy work on the machine (renders, builds, games) slows the local model and can make a task reach its time budget; it then ends in checkpoint, not in a failure.",
                          "follow": "Use status or wait with the task ID returned by submit"
                      },
                      "input_capabilities": {
                          "source": "Read doctor.input_capabilities for the installed profile",
                          "text": "Text is accepted",
                          "images": "false means unavailable; null means unverified. For either, supply textual evidence and assign visual verification to review_checks if needed."
                      },
                      "questions": "Blocking questions are returned as needs_input",
                      "review_checks": "Independent checks stay in awaiting_review after automated checks pass. Confirm with review --checks-verified and a note.",
                      "failure_codes": {
                          "no_changes": "The task required a patch and produced none",
                          "setup_failed": "A project setup command failed before model execution; see artifacts.setup_logs",
                          "exploration_limit": "Legacy: no longer produced; the exploration threshold is an event and budgets end in checkpoint",
                          "vision_unavailable": "The active model rejected image input",
                          "timeout": "Execution time exceeded without a confirmed patch",
                          "timeout_with_patch": "Execution time exceeded outside the worker phase; inspect artifacts.patch and revalidate before use",
                          "check_timeout": "An acceptance check ran past check_timeout_s after the worker finished; the candidate patch is kept",
                          "policy_violation": "At a stop, the patch touched forbidden paths or the worker committed",
                          "sandbox_unavailable": "The worker OS sandbox could not be applied; the task fails as an infrastructure error instead of running the worker unconfined"
                      },
                      "diagnostics": {
                          "queue_s": "Seconds waiting for the shared execution slot",
                          "failure_phase": "Engine phase when a failure or cancellation was recorded",
                          "patch_available": "Whether a nonempty patch was confirmed"
                      },
                      "guarantees": ["source unchanged until explicit apply", "frozen inputs",
                                     "the worker phase runs inside an OS sandbox when one is available; "
                                     "a task whose sandbox cannot be applied fails instead of running unconfined",
                                     "passing checks does not mean approved", "unknown consumption is null"],
                      "configuration": "One installed default; no model, harness or engine knowledge is required"}
        elif args.action == "doctor":
            profile = config.resolve()
            result = {"executables": harnesses.installed(), "profile": profile,
                      "input_capabilities": {"text": True, "images": False if harnesses.text_only(profile) else None},
                      "state": str(config.state_root()), "isolation": sandbox.describe()}
        elif args.action == "profiles":
            result = config.resolve()
        elif args.action == "adopt":
            result = engine.adopt(args.candidate)
        else:
            previous = config.production_config().with_suffix(".previous.toml")
            if not previous.exists():
                raise ValueError("No previous profile")
            result = engine.adopt(previous)
        if isinstance(result, dict) and "status" in result and args.action != "_work":
            visible = {"schema","id","status","goal","source_repo","base_commit","created_at","updated_at",
                       "finished_at","finalized","result_status","summary","questions","report_available","checks_passed","empty_diff",
                       "review_checks","review_checks_verified",
                       "stop_reason","verified_clean_clone","setup_outputs","verification","patch_sha256","session_id","observed_session_id",
                       "guidance","exploration_threshold_s","local_correction",
                       "reason","failure_code","failure_phase","queue_s","patch_available","changed_paths","forbidden_paths","worker_committed","artifacts","checks",
                       "usage","supervisor_usage","attempts","memory","machine_before","machine_after","server_reused","native_metrics","execution_s","approved","review_note","applied",
                       "apply_note","savings","engine_version","engine_build","wait_timed_out"}
            result = {k:v for k,v in result.items() if k in visible}
            if not getattr(args, "details", False):
                result["attempts"] = [dict(a, usage={k:v for k,v in a.get("usage", {}).items() if k != "raw"})
                                      for a in result.get("attempts", [])]
                sup = result.get("supervisor_usage")
                if isinstance(sup, dict) and "response_usage" in sup:
                    result["supervisor_usage"] = {k: v for k, v in sup.items() if k != "response_usage"}
                native = result.get("native_metrics")
                if isinstance(native, dict):
                    import statistics
                    native = dict(native)
                    native.pop("requests", None)  # totals stay visible
                    for key in ("decode_tps", "ttft_s"):
                        values = native.pop(key, None)
                        if values:
                            native[key + "_summary"] = {"count": len(values), "min": min(values),
                                                        "median": statistics.median(values), "max": max(values)}
                    result["native_metrics"] = native
        print(json.dumps(result, ensure_ascii=False))
        if isinstance(result, dict) and result.get("status") in ("failed", "cancelled", "interrupted"):
            return 1
        return 0
    except (ValueError, OSError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 2

if __name__ == "__main__":
    sys.exit(main())
