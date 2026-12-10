```text
 .-----------.
 | o  o  o   |        ____   _       __   ______   _   __
 |-----------|       / __ \ | |     / /  / ____/  / | / /
 |  .-----.  |      / / / / | | /| / /  / __/    /  |/ /
 |  | + - |  |     / /_/ /  | |/ |/ /  / /___   / /|  /
 |  '-----'  |     \____/   |__/|__/  /_____/  /_/ |_/
 '-----------'
```

*Fresh patches, baked locally.*

Owen is a local engine that carries out software tasks for Claude, Codex or a human.
Give it a goal and a repository. It selects a configured local worker, works in an isolated
Git clone, runs acceptance checks and returns a patch for review. It does not write into the
source repository until a reviewed patch is explicitly applied.

## Start here

- Start with the [five-minute guide in English](docs/GUIDE.md) or [the Italian version](docs/MANUALE.md).
- Product use and JSON contract: [docs/CONTRACT.md](docs/CONTRACT.md).
- Architecture and folder map: [DESIGN.md](DESIGN.md).
- Current operational limits: [CONTEXT.md](CONTEXT.md).
- Tests: python3 -B -m unittest discover -s tests -v.

The installed entry point is owen; owen contract returns the public contract without reading this repository. Use doctor to inspect installed tools and the selected profile.
Supervising a task usually needs one command:

```text
owen run --repo . --goal "Fix the crash" --check "python3 -m pytest"
```

It submits the task, waits and ends with a compact verdict (task id and status, files
touched, the clean-clone check results, the review checks that remain, the worker's own
report, the diff location and hash and the next command) instead of the full status JSON
(`--full` keeps that JSON available). `owen submit` with the same flags returns the ID
immediately and `owen wait TASK` resumes waiting for it. Review (`owen review TASK`) and
apply (`owen apply TASK`) stay separate steps that run never performs. Keep one short,
dedicated session per supervised task: rereading a long conversation dominates the frontier
cost, and the verdict replaces re-reading the task state.
To follow the work: owen watch shows the newest active task live (files changed, worker actions,
local model tokens); owen stats lists all tasks with time, outcome, local tokens and the
frontier tokens of the supervisor that handled them (from local transcripts). No view claims savings.
A stop never discards work: `owen checkpoint TASK` and `owen continue TASK --note TEXT` stop and
resume the same worker session, and every patch in review was verified on a fresh clone. See
[Stops keep the work](docs/CONTRACT.md#stops-keep-the-work).
The default profile is provisional: it is not a claim of superiority or frontier token savings.

Owen runs up to `max_concurrent_tasks` tasks at once: one global limit taken from the active
production profile, default one, so installations that do not set it run a single task. Keep the
ID returned by `owen submit` and use `owen status TASK` or `owen wait TASK`. `waiting_for_turn`
means the task waits for a free slot; regular tasks go ahead of waiting experimental ones.
Owen does not coordinate with other programs: heavy work on the same machine slows the model.
See the [public contract](docs/CONTRACT.md#waiting-for-execution).

## Folder map

| Path | Purpose |
|---|---|
| bin/owen | Public command for supervisors |
| owen/engine.py | Task lifecycle, workspace, verification, review and patch delivery |
| owen/harnesses.py | OpenCode, Qwen Code and Aider |
| owen/runtimes.py | Local model lifecycle and identity checks |
| owen/config.py | Complete execution profiles |
| owen/monitor.py | Views for humans: list, watch and stats |
| owen/frontier.py | Supervisor tokens attributed to tasks from local transcripts |
| models.toml | Model catalogue |
| profiles.toml | Selected production execution profile |
| state/tasks/ | Requests, frozen profiles, events, logs, patches and results |
| tests/ | Tests of the engine, not model benchmarks |

**Owen Lab** lives in the separate `owen-lab` repository and uses the public interface.
This product imports no laboratory module, benchmark, experiment note or promotion history.
A future dashboard can use the same commands and structured task results.
