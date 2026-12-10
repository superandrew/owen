"""Human views of tasks: a live view of one task and a table of all of them.

They never start, stop or change a task; stats refreshes the frontier attribution kept beside
each task record (supervisor_usage.json).
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from datetime import datetime, timezone

from . import config, engine, frontier, runtimes, store

ACTIVE = {"queued", "waiting_for_turn", "preparing", "starting_model", "running", "checking",
          "verifying", "finalizing"}
WAITING = {"queued", "waiting_for_turn"}


def _tasks(root=None):
    base = Path(root or config.state_root()) / "tasks"
    rows = []
    for path in base.glob("*/task.json"):
        try:
            rows.append(engine.status(path.parent.name, root))
        except (OSError, ValueError):
            pass
    return sorted(rows, key=lambda t: t.get("created_at", ""))


def pick(root=None):
    """The task at work, else the next one in the queue, else the newest task."""
    rows = _tasks(root)
    if not rows:
        raise ValueError("No tasks in " + str(Path(root or config.state_root()) / "tasks"))
    working = [t for t in rows if t.get("status") in ACTIVE - WAITING]
    waiting = [t for t in rows if t.get("status") in WAITING]
    return (working[-1] if working else waiting[0] if waiting else rows[-1])["id"]


def newest(root=None):
    rows = _tasks(root)
    if not rows:
        raise ValueError("No tasks yet")
    return rows[-1]["id"]


def render_list(root=None, limit=30):
    rows = _tasks(root)[-limit:]
    out = [f"{'when':<11} {'task':<8} {'state':<16} {'repo':<16} goal"]
    for t in rows:
        when = datetime.fromisoformat(t["created_at"]).astimezone().strftime("%d/%m %H:%M") if t.get("created_at") else "?"
        state = "queued" if t.get("status") in WAITING else str(t.get("status"))
        out.append(f"{when:<11} {t['id'][:8]:<8} {state[:16]:<16} {Path(t.get('source_repo', '?')).name[:16]:<16} "
                   + (t.get("goal") or "").replace("\n", " ")[:70])
    return "\n".join(out) if rows else "No tasks yet"


def watch_list(root=None):
    """Follow task changes, including new submissions after an idle period."""
    tty = sys.stdout.isatty()
    previous = None
    try:
        while True:
            text = render_list(root)
            if text != previous:
                if tty:
                    sys.stdout.write("\x1b[H\x1b[2J")
                print(text, flush=True)
                previous = text
            time.sleep(3)
    except KeyboardInterrupt:
        return 0


def queue(root=None):
    """Active tasks in order: the one at work first, then the waiting ones by submission."""
    rows = [t for t in _tasks(root) if t.get("status") in ACTIVE]
    return [t for t in rows if t["status"] not in WAITING] + [t for t in rows if t["status"] in WAITING]


def _lines(path, limit=200_000):
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - limit))
            return f.read().decode(errors="replace").splitlines()
    except OSError:
        return []


def _seconds(t):
    if t.get("execution_s") is not None:
        return t["execution_s"]
    try:
        start = datetime.fromisoformat(t["created_at"])
        end = datetime.fromisoformat(t["finished_at"]) if t.get("finished_at") else (
            datetime.now(timezone.utc) if t.get("status") in ACTIVE else datetime.fromisoformat(t["updated_at"]))
        return (end - start).total_seconds()
    except (KeyError, ValueError, TypeError):
        return None


NO_SERVER_LOG = "not observable (no task-owned server log)"
TOKEN_HEADERS = {"server_reported": "local model tokens (server-reported)",
                 "ambiguous": "local model tokens (ambiguous on the shared server)",
                 "unavailable": "local model tokens"}


def local_token_view(folder):
    """What the token line can honestly show for this task.

    Figures when the model server lets this task's requests be read alone: a task-owned log,
    or this task's exclusive spans of the shared managed server log. Otherwise a short
    reason: ambiguous when concurrent tasks on the shared server make the requests
    impossible to attribute, or the specific reason the metrics are unavailable."""
    try:
        profile = store.read(folder / "profile.json")
        obs = runtimes.observations(folder, profile)
    except (OSError, ValueError, KeyError):
        return {"availability": "unavailable", "reason": NO_SERVER_LOG}
    if obs.get("availability") == "server_reported":
        return {"availability": "server_reported", "source": obs.get("source"),
                "tokens": dict(obs["totals"], requests=len(obs["requests"]),
                               complete=obs["request_coverage"]["complete"],
                               decode_tps=obs["decode_tps"][-1] if obs["decode_tps"] else None)}
    if obs.get("availability") == "ambiguous":
        names = ", ".join(name[:8] for name in obs.get("concurrent_tasks") or [])
        return {"availability": "ambiguous",
                "reason": f"ambiguous: tasks {names or 'unknown'} ran on the shared server at the same"
                          f" time; its log cannot say which request was whose"}
    return {"availability": "unavailable", "reason": obs.get("note") or NO_SERVER_LOG}


def local_tokens(folder):
    """Server-reported tokens of the task's own requests, or None when the log cannot be
    scoped to this task alone (concurrent tasks, a rotated log, or no log at all)."""
    return local_token_view(folder).get("tokens")


def agent_steps(folder, keep=12):
    """Last actions of the worker, from structured harness logs; raw lines otherwise."""
    ws = str(folder / "workspace") + "/"
    out = []
    for line in _lines(folder / "worker.log"):
        try:
            ev = json.loads(line)
        except ValueError:
            if line.strip():
                out.append(line.strip()[:140])
            continue
        if not isinstance(ev, dict):
            continue
        part = ev.get("part") or {}
        when = datetime.fromtimestamp(ev.get("timestamp", 0) / 1000).strftime("%H:%M:%S") if ev.get("timestamp") else "        "
        if ev.get("type") == "tool_use":
            st = part.get("state") or {}
            arg = st.get("input") or {}
            what = next((arg[k] for k in ("filePath", "command", "pattern", "path") if arg.get(k)), "")
            what = str(what).replace(ws, "").replace("\n", " ")
            out.append(f"{when}  {part.get('tool', '?'):<6} {what[:100]}  [{st.get('status', '')}]")
        elif ev.get("type") == "text" and str(part.get("text", "")).strip():
            out.append(f"{when}  says   " + part["text"].strip().replace("\n", " ")[:110])
    return out[-keep:]


def changed_files(folder):
    ws = folder / "workspace"
    if not (ws / ".git").exists():
        return None
    diff = subprocess.run(["git", "-C", str(ws), "diff", "--stat", "HEAD"], capture_output=True, text=True).stdout.strip()
    new = subprocess.run(["git", "-C", str(ws), "ls-files", "--others", "--exclude-standard"],
                         capture_output=True, text=True).stdout.split()
    return {"diff": diff, "new": new}


def _clock(iso):
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%H:%M:%S")
    except (TypeError, ValueError):
        return "?"


def _dur(s):
    if s is None:
        return "-"
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m{s % 60:02d}s"


def _n(v):
    return "-" if v is None else f"{v:,}"


def render(task_id, root=None):
    folder = engine.task_dir(task_id, root)
    t = engine.status(task_id, root)
    out = []
    att = (t.get("attempts") or [{}])[-1]
    shown = "QUEUED" if t.get("status") in WAITING else t.get("status", "?").upper()
    out.append(f"OWEN  {datetime.now():%H:%M:%S}  task {task_id[:8]}  {shown}"
               f"  attempt {att.get('attempt', '-')}  elapsed {_dur(_seconds(t))}")
    out.append(f"repo   {t.get('source_repo', '?')} @ {str(t.get('base_commit', ''))[:8]}")
    out.append("goal   " + (t.get("goal") or "").replace("\n", " ")[:240])
    line = queue(root)
    if len(line) > 1 or (line and line[0]["id"] != task_id):
        out.append("-- queue")
        for i, q in enumerate(line):
            state = "queued" if q["status"] in WAITING else q["status"]
            mark = ">" if q["id"] == task_id else " "
            out.append(f" {mark} {i + 1}. {q['id'][:8]}  {state:<15} {(q.get('goal') or '').replace(chr(10), ' ')[:90]}")
    out.append("-- steps")
    events = []
    for line in _lines(folder / "events.jsonl"):
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
    for e in events[-6:]:
        extra = e.get("status") or e.get("attempt") or ""
        out.append(f"   {_clock(e.get('time'))}  {e.get('kind')} {extra}")
    files = changed_files(folder)
    out.append("-- files changed")
    if files is None:
        out.append("   workspace not available")
    else:
        out.append("   " + (files["diff"].replace("\n", "\n   ") if files["diff"] else "none yet"))
        if files["new"]:
            out.append("   new: " + " ".join(files["new"]))
    out.append("-- worker")
    out.extend("   " + s for s in agent_steps(folder) or ["nothing yet"])
    view = local_token_view(folder)
    tok = view.get("tokens")
    out.append("-- " + TOKEN_HEADERS.get(view["availability"], "local model tokens"))
    if tok:
        out.append(f"   requests {tok['requests']}  prompt {_n(tok['prompt_tokens'])} (cached {_n(tok['cached_prompt_tokens'])},"
                   f" new {_n(tok['uncached_prompt_tokens'])})  output {_n(tok['completion_tokens'])}"
                   f"  last {tok['decode_tps'] or '-'} tok/s")
    else:
        out.append("   " + view["reason"])
    f = frontier.load(folder)
    if f and f.get("availability") == "attributed":
        out.append(f"-- frontier (supervisor) tokens so far, {f['responses']} responses: cache read {_n(f['cache_read_tokens'])},"
                   f" new {_n(f['input_tokens'] + f['cache_write_tokens'])}, output {_n(f['output_tokens'])}"
                   + ("  (shared with tasks launched together)" if f.get("shared_with") else ""))
    else:
        out.append("-- frontier (supervisor) tokens: attributed at review, apply and stats")
    if t.get("checks"):
        ok = sum(1 for c in t["checks"] if c.get("returncode") == 0 or c.get("passed"))
        out.append(f"-- checks  {ok}/{len(t['checks'])} passed")
    if t.get("summary"):
        out.append("-- worker summary: " + t["summary"][:300])
    if t.get("status") not in ACTIVE:
        patch = "none" if t.get("patch_available") is False else (t.get("artifacts") or {}).get("patch")
        out.append(f"== ended: {t.get('status')}   patch: {patch}")
        if t.get("reason"):
            out.append(f"   {t.get('failure_code') or t.get('failure_phase') or 'reason'}   {t['reason']}")
        if t.get("questions"):
            out.append("   Questions blocking this task")
            out.extend(f"   - {question}" for question in t["questions"])
        if t.get("review_checks") and not t.get("review_checks_verified"):
            out.append("   Independent review checks")
            out.extend(f"   - {check}" for check in t["review_checks"])
    return "\n".join(out), t.get("status") in ACTIVE


def resolve(prefix, root=None):
    """A full task id from the short prefix the views print."""
    if prefix is None or len(prefix) == 32:
        return prefix
    found = [t["id"] for t in _tasks(root) if t["id"].startswith(prefix)]
    if len(found) != 1:
        raise ValueError(f"No single task starts with {prefix!r}")
    return found[0]


def watch(task_id=None, root=None, interval=3.0, once=False):
    task_id = resolve(task_id, root)
    tty = sys.stdout.isatty() and not once
    try:
        while True:
            text, active = render(task_id or pick(root), root)
            if tty:
                sys.stdout.write("\x1b[H\x1b[2J")
            print(text, flush=True)
            if once or not active:
                return 0
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


def stats(root=None):
    tasks = _tasks(root)
    sup = frontier.refresh(tasks, lambda tid: engine.task_dir(tid, root))
    rows = []
    for t in tasks:
        folder = engine.task_dir(t["id"], root)
        f = sup.get(t["id"]) or frontier.load(folder)
        rows.append({"id": t["id"], "created_at": t.get("created_at"), "repo": Path(t.get("source_repo", "?")).name,
                     "status": t.get("status"), "attempts": len(t.get("attempts") or []),
                     "seconds": _seconds(t), "checks_passed": t.get("checks_passed"),
                     "approved": t.get("approved"), "local_tokens": local_tokens(folder),
                     "supervisor_tokens": f, "goal": (t.get("goal") or "")[:200]})
    done = [r for r in rows if r["status"] not in ACTIVE]
    measured = [r["local_tokens"] for r in rows if r["local_tokens"]]
    attributed = [r["supervisor_tokens"] for r in rows
                  if (r["supervisor_tokens"] or {}).get("availability") == "attributed"]
    summary = {"tasks": len(rows), "finished": len(done),
               "by_status": {s: sum(1 for r in rows if r["status"] == s) for s in sorted({r["status"] for r in rows})},
               "checks_passed": sum(1 for r in done if r["checks_passed"]),
               "approved": sum(1 for r in done if r["approved"]),
               "worker_seconds": round(sum(r["seconds"] or 0 for r in rows)),
               "local_tokens": {k: sum(m[k] for m in measured) for k in
                                ("prompt_tokens", "cached_prompt_tokens", "uncached_prompt_tokens", "completion_tokens")}
               if measured else None,
               "local_tokens_tasks_measured": len(measured),
               "supervisor_tokens": frontier.summary(attributed),
               "supervisor_tokens_tasks_attributed": len(attributed),
               "note": "Frontier tokens are attributed from local transcripts (" + frontier.SCOPE + "). "
                       "No savings are claimed without a comparison against the same work done directly."}
    return {"tasks": rows, "summary": summary}


def render_stats(data):
    out = [f"{'':<36}{'local model':^27} {'frontier (supervisor)':^28}",
           f"{'when':<11} {'task':<8} {'status':<15} {'time':>6}  {'prompt':>9} {'new':>8} {'out':>7}"
           f"  {'cache rd':>10} {'new':>7} {'out':>6} ok"]
    for r in data["tasks"]:
        tok = r["local_tokens"] or {}
        f = r["supervisor_tokens"] or {}
        att = f.get("availability") == "attributed"
        when = datetime.fromisoformat(r["created_at"]).astimezone().strftime("%d/%m %H:%M") if r["created_at"] else "?"
        state = "queued" if r["status"] in WAITING else str(r["status"])
        ok = "yes" if r["approved"] else ("chk" if r["checks_passed"] else ("no" if r["checks_passed"] is False else "-"))
        shared = "*" if f.get("shared_with") else " "
        out.append(f"{when:<11} {r['id'][:8]:<8} {state[:15]:<15} {_dur(r['seconds']):>6}  {_n(tok.get('prompt_tokens')):>9}"
                   f" {_n(tok.get('uncached_prompt_tokens')):>8} {_n(tok.get('completion_tokens')):>7}"
                   f"  {_n(f.get('cache_read_tokens') if att else None):>10}"
                   f" {_n(f['input_tokens'] + f['cache_write_tokens'] if att else None):>7}"
                   f" {_n(f.get('output_tokens') if att else None):>6}{shared}{ok}")
    s = data["summary"]
    out.append("")
    out.append(f"{s['tasks']} tasks, {s['finished']} finished: checks passed {s['checks_passed']}, approved {s['approved']};"
               f" worker time {_dur(s['worker_seconds'])}")
    if s["local_tokens"]:
        lt = s["local_tokens"]
        out.append(f"local model ({s['local_tokens_tasks_measured']} tasks): prompt {_n(lt['prompt_tokens'])}"
                   f" (new {_n(lt['uncached_prompt_tokens'])}), output {_n(lt['completion_tokens'])}")
    st = s["supervisor_tokens"]
    if st:
        out.append(f"frontier ({s['supervisor_tokens_tasks_attributed']} tasks, {st['responses']} responses, each counted once):"
                   f" cache read {_n(st['cache_read_tokens'])}, new {_n(st['input_tokens'] + st['cache_write_tokens'])},"
                   f" output {_n(st['output_tokens'])}")
    out.append("* = launched together with other tasks: they share the same frontier responses.")
    out.append("ok: yes approved, chk checks passed, no checks failed. No savings are claimed.")
    return "\n".join(out)
