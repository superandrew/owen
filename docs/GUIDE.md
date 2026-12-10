# Owen in five minutes

[Leggi in italiano](MANUALE.md)

You want to add a button to an app, fix a bug, or automate a chore. Ask Claude Code
or Codex to hand part of the work to Owen. A worker runs on your computer in a
copy of the project. You can see what changed before it goes into the original.

## Who does what

| Who | What they do |
|---|---|
| **You** | Decide what you want the software to do. |
| **The supervisor** (Claude Code or Codex) | Turns your request into a clear task and reviews the code and tests when it comes back. |
| **Owen** | Prepares the working copy, starts the local worker, runs the checks, and returns a patch. |
| **The local worker** | Reads the project and decides how to write the code and its tests. |
| **The lab** | Runs comparisons on new models and tools. It can suggest an update to the setup you use every day. |

A **patch** shows which files would change and which lines would be added or removed.
The project keeps its own development instructions. The supervisor knows how to call
Owen.

## Your first task

Imagine an app shows a blank page when a search finds nothing. You could ask:

> Hand this task to Owen. When a search finds nothing, show “No results.” When
> there are results, the list should work as before. Ask the worker to test both
> cases. Show me the patch and the checks before applying it.

This tells the worker **what should happen** and **how to tell whether it worked**.
The worker chooses the solution. If explaining the task already means writing the
algorithm and the exact tests, reconsider whether handing it off will save time.

1. The supervisor picks a **repository**, the folder Git uses to track the project.
   Start from a saved Git commit with a clean working tree. Owen makes a copy of
   that version.
2. The supervisor submits the goal, the useful context, and the checks to run.
   Owen returns a task ID so the supervisor can follow it.
3. The worker changes the code and writes tests in the copy. Owen runs the checks
   supplied with the task or already configured for the project, then runs them
   again on a fresh copy with only the patch applied, so nothing left behind in the
   worker's copy can make the result look green.
4. The supervisor reads the patch and checks that it solves the problem. Applying
   an approved patch is a separate step. Owen checks that the original project
   is still at the starting version before it applies anything.

### From the terminal

Claude Code or Codex can handle these steps for you. If you want to follow the task
yourself, use the installed `owen` command:

| Command | When to use it |
|---|---|
| `owen contract` | See what the version you are running supports. |
| `owen doctor` | Check available tools and the active profile. |
| `owen run --repo PATH --goal "..." --check CMD` | The whole path in one command: submit, wait and print a compact verdict. |
| `owen submit --repo PATH --goal "..." --check CMD` | Submit a task in the background and get its ID (or use `--request FILE.json`). |
| `owen list --watch` or `owen watch ID` | Follow the task list or follow one task in detail. |
| `owen status ID` or `owen wait ID` | Get a status update or wait for the outcome. |
| `owen checkpoint ID` | Stop the worker at its next safe point and keep its work. |
| `owen continue ID --note "..."` | Resume a stopped task in the same worker session, with a note. |
| `owen cancel ID` | Ask Owen to stop a task, including one that is still waiting. |

`owen run` ends with a compact verdict instead of the full status: the task status, the
files touched, the check results from the fresh copy, the points that still need manual
verification, the worker's own report, where the patch is and its hash, and the next
command. Add `--full` to that command to read the status JSON. If you submitted earlier,
`owen wait ID` resumes waiting for that ID. The same flags (`--goal`, `--acceptance`,
`--context` and a repeatable `--check`) work for `run` and `submit`; `--request
FILE.json` remains available. A failure or checkpoint verdict says what happened and
which logs to read. Run never approves or applies anything.

If Claude Code or Codex supervises the task, keep the supervision in one short, dedicated
session per task: rereading a long conversation dominates the cost, and the verdict is
built to replace re-reading the task state.

Save `FILE.json` outside the repository so the file itself does not make the working
tree dirty. This example uses Python's test runner. Use the test command for your
project.

```json
{
  "goal": "Show No results when a search finds nothing.",
  "acceptance": "Show the message for an empty search. Keep the existing results list when there are matches. Tests cover both cases.",
  "checks": ["python3 -B -m unittest discover -s tests -q"]
}
```

Here is how to read the status:

- **`queued` or `waiting_for_turn`** means the task was accepted. Owen starts it when a
  slot frees; by default one task runs at a time (the production profile's
  `max_concurrent_tasks` can allow more).
- **`running`, `checking` or `verifying`** means the worker is making changes or
  Owen is running the checks, first in the worker's copy and then on a fresh one.
- **`awaiting_review`** means it is time to open the patch at `artifacts.patch`.
  Check that it actually solves the problem. The existing tests can pass even when
  the patch is empty.
- **`checkpoint`** means the worker stopped before finishing: its time ran out, you
  asked it to stop, or the fresh copy disagreed with its checks. Nothing is lost:
  the copy, the patch and the worker's session are kept. Read `stop_reason` and
  `reason`, then resume with `owen continue ID --note "..."` or end with `owen cancel ID`.
- **`needs_input`** means the worker asked a question: answer it with
  `owen continue ID --note "..."`.
- **`failed` or `interrupted`** means you should read the failure reason before
  deciding how to continue.

After reviewing the patch, the supervisor can record an approval with
`owen review ID --decision approve --note "Why this is ready"` and apply it
with `owen apply ID`. Use the same ID you followed during the task.

## One local correction on near-misses

The production profile sets `max_attempts = 2`. When the patch a task delivers fails its
acceptance checks, Owen gives it exactly one further attempt before handing it back: the
same goal, the same base commit and the same rules, in a fresh worker session in the same
working copy, and the task's remaining worker time is shared between the two attempts.
You see it in the result: the task records two attempts, each with its own patch
(`patch-attempt-N.patch`), check logs and worker logs, and the result carries
`local_correction`. If the correction fails again the task ends `failed` with the
diagnosis, and only the final clean-clone-verified patch can reach review. No correction
follows a cancel, a requested checkpoint, a policy violation, a setup or infrastructure
error, or an exhausted budget; only a check that ran and failed counts, not one that
could not start. With `max_attempts = 1` the behaviour is exactly as before — the
repository's default profile keeps that value. See the
[contract](CONTRACT.md#one-local-correction-on-near-misses).

## What if the computer is busy with something else?

Owen runs one task at a time by default, and does not coordinate with other programs. The
active production profile can raise `max_concurrent_tasks` so several tasks run at once. If you
use the computer for heavy work at the same time, the model slows down, like any other program. A task
that runs out of time because of it stops in `checkpoint` with its work kept, and you can
continue it later. Tests that need a quiet machine belong to the lab.

## When to use the lab

For everyday work, Owen has a default **profile**. It combines the **model** that
generates text, the **runtime** that runs the model, and the **harness** that lets
the worker read files, edit code, and run commands.

When a new model or tool comes out, the lab can try it on the same tasks as the
current profile. Use the installed engine so lab tests wait their turn behind regular
work. The lab records which tasks passed, how long they took, and the memory and
token use it could observe. **Tokens** are pieces of text a model reads or writes.
A missing measurement means the value is unknown.

To see whether delegation saves effort, compare it with doing the same task
directly. Include preparation, failed attempts, and review all the way to an
accepted patch. A lab recommendation becomes the default after an explicit decision.

For exact commands and response fields, see the [public contract](CONTRACT.md).
For running comparisons, read the Owen Lab README in the separate `owen-lab` repository.
