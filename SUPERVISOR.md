# Supervisor entry point

The common case is one command: `owen run --repo PATH --goal TEXT --check CMD` submits,
waits and prints a compact verdict with the next command (`--full` prints the status JSON).
`owen submit` with the same flags returns the ID immediately; `owen wait TASK` resumes
waiting for an existing id. Run never approves or applies.

Keep one short, dedicated session per supervised task: rereading a long conversation
dominates the frontier cost, and the verdict replaces re-reading the task state.

Read `owen contract` for the installed interface and its `delegation` guidance.
Use `owen doctor` when the work depends on a specific input capability.
Follow [Delegating and reviewing a task](docs/CONTRACT.md#delegating-and-reviewing-a-task)
to choose the scope, write the request and verify the result independently.
`docs/CONTRACT.md` is the operational contract for Claude, Codex and human callers.
