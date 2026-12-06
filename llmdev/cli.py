import argparse
import json
from pathlib import Path
import sys
import time

from . import config, engine, harnesses, monitor, store, resources


HELP = """Owen: local engine that carries out software tasks and returns a patch for review

usage: owen <command> [options]           owen <command> -h for its options

The older llm-dev command remains a compatibility alias and shares exactly the
same configuration, saved tasks, active profile and GPU queue.

Follow the work
  list                tasks, newest last
  watch [TASK]        live view (default: the task at work, then waiting tasks)
  stats               all tasks: time, outcome, local and frontier tokens

TASK is the full id or its first characters; status, wait and events default to the newest task

Tasks
  submit              start a task in the background (--repo, --request)
  run                 run a task and wait for it
  status [TASK]       task state as JSON
  wait [TASK]         wait until the task ends
  events [TASK]       the task's event log
  cancel TASK         stop a task
  review TASK         approve or reject the patch (--decision, --note)
  apply TASK          apply an approved patch to the source repository

Setup
  contract            the public JSON contract
  doctor              installed tools and the selected profile
  profiles            the selected execution profile
  configure-project   acceptance checks for a repository (--repo, --check)
  adopt / rollback    change or restore the production profile
  resource / resource-status   run a job under the shared GPU lock, or show it

Global option: --state DIR  use a separate task directory
"""


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(HELP, end="")
        return 0
    p = argparse.ArgumentParser(prog="owen", description="Owen: local software execution engine")
    p.add_argument("--state", help="Separate task/artifact directory")
    sub = p.add_subparsers(dest="action", required=True)
    for name in ("run", "submit"):
        q = sub.add_parser(name)
        q.add_argument("--repo", required=True)
        q.add_argument("--request", required=True, help="JSON file: goal, acceptance text and check commands")
        q.add_argument("--profile")
        q.add_argument("--profile-file", help="Explicit experimental profile; does not change production")
        q.add_argument("--details", action="store_true", help="Include full measurement records")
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
    q = sub.add_parser("watch", help="Live view of a task (default: the newest active one)")
    q.add_argument("task", nargs="?")
    q.add_argument("--once", action="store_true", help="Print one frame and exit")
    q.add_argument("--interval", type=float, default=3.0)
    sub.add_parser("list", help="Tasks, newest last: when, id, state, repo, goal")
    q = sub.add_parser("stats", help="Table of all tasks with time, outcome and local tokens")
    q.add_argument("--json", action="store_true")
    q = sub.add_parser("review")
    q.add_argument("task")
    q.add_argument("--decision", choices=("approve", "reject"), required=True)
    q.add_argument("--note", required=True)
    q = sub.add_parser("configure-project")
    q.add_argument("--repo", required=True)
    q.add_argument("--check", action="append", required=True)
    q.add_argument("--setup", action="append", default=[])
    q = sub.add_parser("resource")
    q.add_argument("--label", default="external job")
    q.add_argument("command", nargs=argparse.REMAINDER)
    sub.add_parser("resource-status")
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
        elif args.action == "resource":
            resources.run(args.command, args.label)
            return 0
        elif args.action == "resource-status":
            result = resources.status()
        elif args.action in ("run", "submit"):
            request = json.loads(Path(args.request).read_text())
            result = engine.submit(args.repo, request, args.profile, args.profile_file,
                                   args.state, background=args.action == "submit", enqueue=args.action == "run")
            if args.action == "run":
                result = engine.work(result["id"], args.state)
        elif args.action == "_work":
            result = engine.work(args.task, args.worker_state or args.state)
        elif args.action == "review":
            result = engine.review(args.task, args.decision, args.note, args.state)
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
                                  "allow_empty": "optional boolean for verification-only tasks; defaults to false",
                                  "setup": "optional explicit project setup commands",
                                  "allowed_paths": "optional repository-relative patterns",
                                  "protected_paths": "additional repository-relative patterns to protect; agent instructions are already protected"},
                      "flow": ["submit", "status/wait/events", "review", "apply"],
                      "scheduling": {
                          "queued": "Task accepted and pending dispatch",
                          "waiting_for_resource": "Task waiting for the shared execution slot",
                          "order": "Jobs run in submission order within their class. Regular tasks and renders go ahead of waiting experiments.",
                          "follow": "Use status or wait with the task ID returned by submit"
                      },
                      "questions": "Returned as needs_input with specific questions when reported by the worker",
                      "failure_codes": {
                          "no_changes": "The task required a patch and produced none",
                          "setup_failed": "A project setup command failed before model execution; see artifacts.setup_logs",
                          "exploration_limit": "OpenCode exhausted the exploration budget without changes",
                          "vision_unavailable": "The active model rejected image input",
                          "timeout": "Execution time exceeded without a confirmed patch",
                          "timeout_with_patch": "Execution time exceeded; inspect artifacts.patch and revalidate before use"
                      },
                      "diagnostics": {
                          "queue_s": "Seconds waiting for the shared execution slot",
                          "failure_phase": "Engine phase when a failure or cancellation was recorded",
                          "patch_available": "Whether a nonempty patch was confirmed"
                      },
                      "guarantees": ["source unchanged until explicit apply", "frozen inputs",
                                     "passing checks does not mean approved", "unknown consumption is null"],
                      "configuration": "One installed default; no model, harness or engine knowledge is required"}
        elif args.action == "doctor":
            profile = config.resolve()
            result = {"executables": harnesses.installed(), "profile": profile,
                      "input_capabilities": {"text": True, "images": False if harnesses.text_only(profile) else None},
                      "state": str(config.state_root()), "isolation": "git workspace and clean worker configuration; not an OS sandbox"}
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
