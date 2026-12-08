"""Supervisor (frontier) tokens attributed to tasks from local Claude Code and Codex transcripts.

Read only, local only. The window of a task is: from the human turn that led to its first mention
(preparation and submission included) to its last mention (wait, review, apply). Every model
response inside the window is counted once per task; tasks whose windows overlap share responses,
and summaries count each response once.
"""
import json
import os
from pathlib import Path
from datetime import datetime, timezone

from . import store

FIELDS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")
SCOPE = ("from the human turn that led to the task's first mention to its last mention; "
         "subagent transcripts and work after the last mention are not counted")


def roots():
    env = os.environ.get("OWEN_TRANSCRIPTS")
    if env is not None:
        return [Path(p) for p in env.split(os.pathsep) if p]
    home = Path.home()
    return [home / ".claude/projects", home / ".codex/sessions"]


def _parse(path):
    """Rows as (turn_start, response_key, usage, raw_line); usage normalized to FIELDS."""
    kind = "codex" if "/.codex/" in str(path) or path.name.startswith("rollout-") else "claude"
    rows = []
    with open(path, errors="replace") as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            start, key, usage = False, None, None
            if kind == "claude":
                m = row.get("message") or {}
                if row.get("type") == "user" and not row.get("isMeta") and not row.get("isSidechain"):
                    c = m.get("content")
                    start = isinstance(c, str) or (isinstance(c, list) and any(
                        isinstance(x, dict) and x.get("type") == "text" for x in c))
                u = m.get("usage") if row.get("type") == "assistant" else None
                if u:
                    key = m.get("id") or row.get("uuid")
                    usage = {"input_tokens": u.get("input_tokens", 0),
                             "cache_read_tokens": u.get("cache_read_input_tokens", 0),
                             "cache_write_tokens": u.get("cache_creation_input_tokens", 0),
                             "output_tokens": u.get("output_tokens", 0)}
            else:
                p = row.get("payload") or {}
                start = row.get("type") == "event_msg" and p.get("type") == "task_started"
                if row.get("type") == "token_usage_record" and isinstance(p.get("usage"), dict):
                    u = p["usage"]
                    key = p.get("response_id") or row.get("ordinal")
                    cached, write = u.get("cached_input_tokens", 0), u.get("cache_write_input_tokens", 0)
                    usage = {"input_tokens": max(0, u.get("input_tokens", 0) - cached - write),
                             "cache_read_tokens": cached, "cache_write_tokens": write,
                             "output_tokens": u.get("output_tokens", 0)}
            rows.append((start, key, usage, line, row.get("timestamp")))
    return kind, rows


def _candidates(since):
    for root in roots():
        if not root.is_dir():
            continue
        for path in root.rglob("*.jsonl"):
            if "subagents" in path.parts:
                continue
            try:
                if path.stat().st_mtime >= since:
                    yield path
            except OSError:
                pass


def attribute(tasks):
    """{task_id: supervisor_usage} for the given task records; unavailable when no transcript names them."""
    ids = {t["id"] for t in tasks}
    if not ids:
        return {}
    since = min(datetime.fromisoformat(t["created_at"]).timestamp() for t in tasks) - 60
    found = {}  # task id -> (first timestamp, file, window)
    for path in _candidates(since):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        present = [i for i in ids if i in text]
        if not present:
            continue
        kind, rows = _parse(path)
        for tid in present:
            hits = [n for n, r in enumerate(rows) if tid in r[3]]
            if not hits:
                continue
            first, last = hits[0], hits[-1]
            start = max((n for n in range(first + 1) if rows[n][0]), default=0)
            stamp = rows[first][4] or ""
            if tid not in found or stamp < found[tid][0]:
                found[tid] = (stamp, path, kind, rows, start, last)
    result = {}
    windows = {}
    for tid, (stamp, path, kind, rows, start, last) in found.items():
        responses = {}
        for _, key, usage, _, _ in rows[start:last + 1]:
            if usage and key is not None:
                responses[str(key)] = usage  # the last snapshot of a streamed response wins
        windows[tid] = (str(path), start, last)
        result[tid] = {"availability": "attributed", "provider": kind, "transcript": str(path),
                       "window": {"from": next((r[4] for r in rows[start:] if r[4]), None),
                                  "to": next((r[4] for r in reversed(rows[:last + 1]) if r[4]), None)},
                       "responses": len(responses),
                       "response_usage": {k: [u[f] for f in FIELDS] for k, u in sorted(responses.items())},
                       **{f: sum(u[f] for u in responses.values()) for f in FIELDS},
                       "computed_at": store.stamp(), "scope": SCOPE}
    for tid, (path, start, last) in windows.items():
        shared = sorted(o for o, (p, s, e) in windows.items() if o != tid and p == path and s <= last and start <= e)
        result[tid]["shared_with"] = shared
    for tid in ids - set(result):
        result[tid] = {"availability": "unavailable", "computed_at": store.stamp(), "scope": SCOPE,
                       "reason": "no local Claude Code or Codex transcript names this task"}
    return result


def summary(usages):
    """Totals over tasks, counting each response once even when task windows overlap."""
    seen = {}
    for u in usages:
        if not u or u.get("availability") != "attributed":
            continue
        for rid, values in (u.get("response_usage") or {}).items():
            seen[(u["transcript"], rid)] = values
    if not seen:
        return None
    return {f: sum(v[i] for v in seen.values()) for i, f in enumerate(FIELDS)} | {"responses": len(seen)}


FILE = "supervisor_usage.json"


def refresh(tasks, task_dir):
    """Recompute and save the attribution of each task beside its record; never raises."""
    try:
        result = attribute(tasks)
        for tid, usage in result.items():
            store.atomic(task_dir(tid) / FILE, usage)
        return result
    except (OSError, ValueError, KeyError):
        return {}


def load(folder):
    try:
        return store.read(folder / FILE)
    except (OSError, ValueError):
        return None
