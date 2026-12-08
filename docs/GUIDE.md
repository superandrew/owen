# Owen in five minutes

[Leggi in italiano](MANUALE.md)

You want to add a button to an app, fix a bug, or check a WebGL scene. Ask Claude Code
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
   supplied with the task or already configured for the project.
4. The supervisor reads the patch and checks that it solves the problem. Applying
   an approved patch is a separate step. Owen checks that the original project
   is still at the starting version before it applies anything.

### From the terminal

Claude Code or Codex can handle these steps for you. If you want to follow the task
yourself, use the installed `owen` command. The older `llm-dev` command remains a
compatible alias and shares the same configuration, saved tasks, profile and GPU queue:

| Command | When to use it |
|---|---|
| `owen contract` | See what the version you are running supports. |
| `owen doctor` | Check available tools and the active profile. |
| `owen submit --repo PATH --request FILE.json` | Submit a task in the background and get its ID. |
| `owen list --watch` or `owen watch ID` | Follow the task list or follow one task in detail. |
| `owen status ID` or `owen wait ID` | Get a status update or wait for the outcome. |
| `owen cancel ID` | Ask Owen to stop a task, including one that is still waiting. |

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

- **`queued` or `waiting_for_resource`** means the task was accepted. If the slot
  is busy, Owen handles the wait.
- **`running` or `checking`** means the worker is making changes or Owen is
  running the checks.
- **`awaiting_review`** means it is time to open the patch at `artifacts.patch`.
  Check that it actually solves the problem. The existing tests can pass even when
  the patch is empty.
- **`needs_input`, `failed`, or `interrupted`** means you should read the
  question or failure reason before deciding how to continue.

After reviewing the patch, the supervisor can record an approval with
`owen review ID --decision approve --note "Why this is ready"` and apply it
with `owen apply ID`. Use the same ID you followed during the task.

## What if a render is already running?

A render produces images or video frames. It often uses the same part of your
computer that runs the model: the GPU. When Owen manages the render, it shares
one GPU slot with software tasks and lab tests. Owen handles access to the slot.

In versions with ordered scheduling, a render that has already started can finish.
Regular tasks and renders waiting for the next slot start in arrival order. Lab
tests that are still waiting go after them. A lab test that has already started
keeps its slot. Look for `scheduling.order` in `owen contract` to see which
rule your installed version uses.

Apps you open independently can still use the GPU. If one interferes with a timed
test, the lab can flag the measurement and repeat it when the machine is quiet.

## When to use the lab

For everyday work, Owen has a default **profile**. It combines the **model** that
generates text, the **runtime** that runs the model, and the **harness** that lets
the worker read files, edit code, and run commands.

When a new model or tool comes out, the lab can try it on the same tasks as the
current profile. Use the installed engine so the lab shares the slot with regular
work. The lab records which tasks passed, how long they took, and the memory and
token use it could observe. **Tokens** are pieces of text a model reads or writes.
A missing measurement means the value is unknown.

To see whether delegation saves effort, compare it with doing the same task
directly. Include preparation, failed attempts, and review all the way to an
accepted patch. A lab recommendation becomes the default after an explicit decision.

For exact commands and response fields, see the [public contract](CONTRACT.md).
For running comparisons, read the Owen Lab README in the separate `llm-dev-lab` repository.
