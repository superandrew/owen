# Supervisor contract

This is the active contract. Historical cards, experiment notes, remembered model preferences
and archived guides do not change it.

## What the supervisor supplies

A task is a request with a natural-language goal and acceptance description. Give it as
flags (`--goal`, `--acceptance`, `--context` and a repeatable `--check`) or as a JSON
file with `--request`; the two forms cannot be mixed.
Supply acceptance check commands in the request or register defaults externally with
`owen configure-project`. The client repository contains its normal project files.
The worker writes the implementation and its tests.
Do not include solution code, implementation pseudocode, exact replacement bodies or a sequence
that solves the algorithm for the worker. Existing public interfaces and behavioral constraints
remain valid requirements.

Required fields are goal (nonempty text) and checks (nonempty list of commands, either
in the task or in external project defaults). Optional fields are acceptance, context,
allowed_paths, protected_paths, setup, review_checks and allow_empty. Set the boolean allow_empty to true
for an explicitly verification-only task. By default a task requires a nonempty patch.
Agent instruction files and directories are always
protected. The request can add protected paths and restrict allowed paths.
Project setup commands run only when explicitly configured; the engine does not install tools
or download model weights automatically. Managed runtimes use offline model loading.
Use explicit setup to stage prepared project dependencies and check essential tools before inference.
Register recurring preparation with `owen configure-project --repo PATH --setup COMMAND`.
Omit `setup` from the task to inherit it. Configure automated checks with `--check` when needed.
Changing setup or checks alone preserves the other project defaults.
Stage dependencies from a prepared environment keyed by the project's lockfile and runtime
version. Keep the versioned checkout clean and keep mutations in the task's own copy.

Concurrent tasks with a compatible managed profile share one Owen-managed server: each task
holds an independent lease, the server outlives the task that started it, a later task joins
the running server, and an independent supervisor stops it once no task uses it. A server
already running that Owen did not start is reused only by an explicitly unmanaged profile;
the engine does not infer its settings from its model name.

The source repository must have a commit and be clean. The engine clones its recorded commit;
uncommitted source work is refused rather than silently omitted.

## Delegating and reviewing a task

1. **Choose a reviewable outcome.** The supervisor owns the scope and dependencies. Group changes
   that can be verified together. Consider splitting where a prerequisite is missing or where
   outcomes can each be verified on their own. Use `owen doctor` when the task depends on an input
   capability. If that capability is unavailable, supply equivalent evidence the worker can use
   or do that part directly.
   Submit dependent work from the commit that contains the first accepted change.
2. **Check the tools before submitting.** Use `owen contract` for the installed interface and
   `owen doctor` for the active profile and reported capabilities. Reproduce the issue or run
   the verifier on the base commit in a prepared copy. Stage the dependencies and generated assets
   needed to exercise the requested behavior. Give the worker a focused check it can run as it works.
   Existing regression checks should pass on that base. A check for the new behavior may fail there.
3. **Describe the outcome and what must be preserved.** Use `goal` for the requested outcome,
   `context` for the smallest useful reproduction, and `acceptance` for observable results and
   invariants. Use `checks` for commands Owen can run. Put independent verification steps for the
   supervisor in `review_checks`. The worker chooses the implementation.
4. **Review the result independently.** Check the patch and verify the requested behavior and
   invariants before approval. Inspect changes to the tests against those same requirements.
   If a task stalls, use the failure phase, logs and patch availability to decide what to do next.
   A `checkpoint` keeps the worker's session: continue it with a note that adds evidence or
   clarifies the requirement, never with solution code. A rejected patch ends the task.
   Retry after a concrete improvement to setup, evidence, checks, scope or demonstrated capability.
   When there is no such improvement, clarify the requirement or take over. Assess total effort
   through review, including the supervisor's diagnosis and failed attempts.

When the result is something the worker cannot observe directly (an image, a sound, a device),
say where to look, what should be different and what must stay the same. Compare before and after
with identical settings. If the task requires the worker to inspect an image, use a
profile whose image input has been verified end to end. A text-only worker can use a written
description and textual checks while the supervisor reviews the artifact independently.
Where output must stay unchanged, a check that produces it and compares it numerically with the
base commit lets the worker catch a regression it cannot observe.
When essential evidence is unavailable, the worker should report the missing prerequisite promptly.

## Commands

| Command | Behavior |
|---|---|
| owen submit --repo PATH (--goal TEXT --acceptance TEXT --context TEXT --check CMD, or --request FILE) | Accept a task and return its ID immediately |
| owen run --repo PATH (the same request flags) | Execute synchronously and print a compact verdict; --full prints the status JSON |
| owen status [TASK] | Read current or final task state (default: newest task) |
| owen wait [TASK] --timeout SECONDS | Wait without spending supervisor dialogue turns |
| owen cancel TASK | Request cancellation, including queued tasks |
| owen checkpoint TASK | Ask a running worker to stop at its next safe point, keeping workspace, patch and session |
| owen continue TASK [--note TEXT] | Resume a `checkpoint` or `needs_input` task in the same worker session and workspace |
| owen events [TASK] | Read structured progress events |
| owen list [--watch] | List tasks. Use `--watch` for live updates until Ctrl-C |
| owen watch [TASK] / stats | Follow one task live or see time, outcomes and tokens |
| owen configure-project --repo PATH [--check COMMAND] [--setup COMMAND] | Register external checks, setup or both. Repeat the flag for multiple commands |
| owen review TASK --decision approve --note TEXT | Record the supervisor's review |
| owen apply TASK | Apply an approved patch to a clean source repository, even after it has moved on, if the patch still applies |
| owen profiles | Inspect the complete selected profile |
| owen doctor | Inspect prerequisites without starting a model |
| owen adopt candidate.toml | Explicitly adopt a validated candidate profile |
| owen rollback | Restore the saved previous profile |

Owen keeps its configuration in ~/.config/owen and its tasks in ~/.local/state/owen. Environment
variables start with OWEN_ and the worker's final line starts with OWEN_RESULT.

The global --state option chooses a task/artifact directory. Production and laboratory use
different state directories. An explicitly supplied --profile-file is an experimental override;
it never changes production. Tasks from every state directory share one queue through the
installed engine; OWEN_QUEUE_LOCK can point tests to another queue.

Background workers and the server supervisors Owen starts always run the same Owen build,
production profile and queue as the owen command that submitted the task, whatever its working
directory is: a directory containing its own owen package (for example the Owen repository
itself) can never shadow the launching build.

## The run verdict

`owen run` submits the task, waits and ends with a compact JSON verdict instead of the status
JSON. It carries the task id and status; the files touched; the diff path, size and sha256;
each check with its result from the clean-clone verification (or the workspace checks, labelled
as such, when verification did not run); the review checks that still need manual verification;
the worker's own report, attributed to the worker and not independently verified; and the next
command to review or continue. A failure or checkpoint also names the reason and `look_at`, the
logs to read. `--full` prints the status JSON as before. Run never approves or applies: review
and apply remain separate steps.

Keep one short, dedicated session per supervised task. Rereading a long conversation dominates
the frontier cost; the verdict replaces re-reading the task state, and the full contract stays
available for details.

## Waiting for execution

After submission, follow the returned task ID with `status`, `watch`, or `wait`.
A task can start as `queued` and move to `waiting_for_turn` before execution. Owen runs up
to `max_concurrent_tasks` tasks at once: one global limit taken from the active production
profile, default 1, so installations that do not set it run a single task. A task submitted
with an experimental --profile-file can never raise that limit, whatever its own profile says.
When a slot frees, the highest-priority waiting task starts: regular tasks go ahead of waiting
experimental ones (submitted with --profile-file), first-in first-out within each class. A slot
stays taken while the task's work runs and is released when the task ends, is cancelled, stops
at a checkpoint or its process dies; if the dead holder left worker children running, the slot
stays taken until those children exit or are stopped. A continued task re-enters the queue. A
cancelled or dead waiting task leaves no ticket or slot behind. `list` shows the tasks and their
states; the display order is independent of dispatch.

Owen does not coordinate with other programs. Requirement: other heavy work on the same machine
(renders, builds, other models) slows the local model; a task that reaches its time budget
because of it ends in `checkpoint` and can be continued. Measurements that need a quiet machine
are the laboratory's responsibility, not Owen's.

## Results and decisions

Task states include queued, waiting_for_turn, preparing, starting_model, running, checking, finalizing,
verifying, needs_input, checkpoint, awaiting_review, approved, rejected, failed, cancelled and interrupted.
Progress is local; supervisors need not poll repeatedly or read a full transcript. Normal replies are compact; --details on run/submit/status/wait includes full measurement records for the laboratory.

awaiting_review means the configured checks, path/commit policy and patch requirement passed. It is not approval,
proof of complete correctness or proof that delegation was efficient. A nonzero harness exit
is recorded separately and must be considered in review.
A worker reports blocking questions in `questions`. A task with a blocking question ends in
`needs_input`. Put visual or other independent verification for the supervisor in `review_checks`
instead. Owen combines the request's review checks with the worker's checklist. A task with
review checks still needs to pass its automated checks and reach `awaiting_review`.
Complete the independent checks and record the result with
`owen review TASK --decision approve --checks-verified --note TEXT`. Applying the patch is separate.
Missing structured worker reporting is marked unavailable.

For failed tasks, a diagnostic failure_code may be present:

| Code | Supervisor action |
|---|---|
| no_changes | Inspect the outcome and narrow the goal if needed. Green checks alone are insufficient. |
| setup_failed | Check the failed command and `artifacts.setup_logs` before using the worker. |
| policy_violation | At a stop the patch touched forbidden paths or the worker committed. |
| check_timeout | The worker finished; an acceptance check ran past `check_timeout_s`. The candidate patch is kept; fix the check or its budget. |
| sandbox_unavailable | The worker OS sandbox could not be applied; an infrastructure error — the task never runs unconfined. Check `owen doctor`'s isolation report. |
| vision_unavailable | Provide the visual requirement in text or use a profile that accepts images. |
| timeout | Check the logs for the phase that hit its budget (outside the worker phase). |
| timeout_with_patch | As timeout, with a patch left outside the worker phase; rerun acceptance before use. |

patch_available indicates that the engine confirmed a nonempty exported patch. A failed
task cannot be approved or applied by the engine, even when it left a patch.
Cancellation also reports whether it left a patch. `failure_phase` gives the phase reached and
`queue_s` is measured separately from the interval reported by `execution_s`, which includes it.

## One local correction on near-misses

When the execution profile allows more than one attempt (`max_attempts = 2`), a near-miss gets
one local correction before it is handed back: a delivered patch whose acceptance checks fail
sends the failing checks' relevant output to the worker for exactly one further attempt, with
the same goal, the same base commit and the same rules, in a fresh worker session in the same
workspace with the failed patch still present, and with the task's remaining worker time budget
shared across the attempts. `max_attempts` caps the task's total worker attempts, continuations
included. No correction follows a cancel or a requested checkpoint (both re-checked immediately
before the second attempt), a policy violation, a setup or infrastructure error, or an exhausted
budget, and only a check that ran and failed triggers it: a check that could not start or that
timed out does not. A corrected task's result carries `local_correction`; each attempt's patch
(`patch-attempt-N.patch`), check logs and worker logs stay inspectable, and only the final
clean-clone-verified patch can reach review. If the correction attempt ends in a checkpoint,
`continue` resumes that attempt's session. If the correction fails again the task ends `failed`
with the diagnosis. The repository's default profile keeps `max_attempts = 1` and production
enables the correction separately; with `max_attempts = 1` behaviour is exactly unchanged.

## Applying an approved patch

`owen apply TASK` refuses while the source repository is dirty, exactly as before: uncommitted
source work is never overwritten or silently mixed with the patch. When HEAD still equals the
task's base commit, the recorded patch is applied as before. When the source repository has
moved on since submission, apply still delivers the patch when the base commit is an ancestor of
the current HEAD and the patch applies without conflicts; the task records the commit it was
applied onto in `applied_onto`. A patch that no longer applies cleanly, or a repository whose
history diverged from the base commit, is refused with a clear message and nothing in the source
repository changes. Applying the verified patch remains a separate step from approval, and the
applied bytes are the reviewed ones.

## Stops keep the work

A budget is never a verdict on the task. When the worker's time budget (`timeout_s`) runs out,
Owen lets the current model step finish (at most `stop_grace_s`, default 300 s) and then stops it.

- If the worker left a patch within policy, Owen applies it once to a fresh clone of the base commit
  and runs setup and checks there (`verifying`). If they pass and leave the tree unchanged, the task
  goes to `awaiting_review` with `stop_reason` and `verified_clean_clone: true`. The approvable bytes
  are recorded in `patch_sha256`; review and apply refuse a patch that differs.
- Otherwise the task ends in `checkpoint`: workspace, patch, verification result and worker session
  are kept. `owen continue TASK [--note TEXT]` resumes the same session with a new budget; the note
  is recorded in `guidance` with its author. `owen cancel TASK` ends it.
- `owen checkpoint TASK` stops a running worker at its next safe point for guidance. A requested
  checkpoint stays resumable even when its patch verifies; such a verified checkpoint can also be
  reviewed as is.
- `needs_input` is resumed the same way: the note answers the worker's questions.
- A continued run must reopen the recorded session (checked in OpenCode's store before launch and in
  the worker's events after). Otherwise it stops as `checkpoint` with `stop_reason`
  `session_mismatch` or `session_unconfirmed`, and the recorded session stays the expected one.

The same clean-clone verification runs when the worker finishes normally and its checks pass in
its workspace: every patch in `awaiting_review` carries `verified_clean_clone: true`. If the clean
clone disagrees (for example a check depended on a file the patch does not carry), the task ends in
`checkpoint` with `stop_reason: clean_clone_failed` and the verification note; it cannot be approved.
Files that project setup creates (untracked right after setup, such as `.venv/` or downloaded data)
are environment, not work: they are listed in `setup_outputs` and left out of the patch, in the
workspace and in the clean clone alike.

Exploration past `exploration_timeout_s` (default 480 s, with 18 completed tool calls and no
changes) is recorded as an `exploration_threshold` event for the supervisor. It does not stop the
worker. Acceptance checks have their own budget, `check_timeout_s` (default 300 s per check).
`failed` is reserved for setup failures, policy violations, check timeouts, failing checks after
the worker reported completion, and infrastructure errors.
## Input capabilities

Owen works on software repositories. The brief and checks define behavior in the project domain.
The worker accepts text. `owen contract` documents how to read the installed profile’s
`owen doctor` input capabilities. In `doctor.input_capabilities.images`, `false` means
the profile is text-only and `null` means image support is unverified.
With a text-only OpenCode profile, image and PDF attachments stay out of the model session.
Supply equivalent text evidence when available and put independent visual verification in
`review_checks`. If inspecting an image is essential for the worker itself, verify the input
capability end to end before delegation.

The public artifacts map contains patch, workspace (for independent post-run validation), event and log locations; consumers must use those returned paths rather than infer a storage layout.

The result includes the source commit, frozen request/profile hashes, attempts, checks, logs,
patch, usage availability and partial memory information. OpenCode/Qwen usage is parsed when a
supported structured record is present; absent usage is null. Aider transcript figures are
rounded estimates. Attempt counters are retained, including interrupted attempts.
Native GPU memory peaks and token-generation latency are not inferred from these partial
measurements.

native_metrics holds the model server's own request figures for the task. They count only the
task's own requests: with one task at a time the task-owned server.log is read as before; with
a shared managed server the log is appended across tasks, so the task's recorded spans of it
are read and a task that ran alone keeps complete metrics. When concurrent tasks made the
shared log impossible to attribute per request, the metrics say so (availability "ambiguous"
with a note and the concurrent task names) instead of presenting mixed totals as the task's
own; a task-owned log or an unattributable span reads as "unavailable".

supervisor_usage holds frontier tokens attributed from local Claude Code and Codex transcripts
that name the task: from the human turn that led to its first mention to its last mention.
It is refreshed at review, apply and stats. Tasks handled together share responses
(shared_with); summaries count each response once. Subagent transcripts and work after the last
mention are not counted. No savings are claimed without a comparison against the same work done
directly.

## Boundaries

The worker receives a clean HOME/configuration directory and no inherited cloud API credentials.
It retains the project's own instructions. On macOS the worker phase runs inside an operating-system
sandbox (`sandbox-exec`, seatbelt): the coding agent and every command it runs can open network
connections only to the local machine (loopback 127.0.0.1/::1 and this host's own addresses; Unix
sockets are limited to the task folder), cannot read the user's home — with its credential stores
(~/.ssh, ~/.aws, ~/.gnupg, ~/.kube, ~/.docker, ~/.netrc, ~/.npmrc) — except Owen's state root and
the resolved tool paths the worker needs, and cannot write anywhere except the task folder (the
workspace, the worker home and the per-task temp directory), device nodes and the harness scratch
area /tmp/opencode that some harnesses use outside TMPDIR. Before each worker launch Owen proves
the profile compiles and that a write outside the task folder is refused; when the sandbox cannot
be applied — another platform, no `sandbox-exec`, or enforcement that does not hold — the task
fails with `sandbox_unavailable` instead of running unconfined. Known limits: seatbelt's `localhost`
matching also covers addresses assigned to this machine; DNS name resolution can still succeed
while the connections it would enable are refused; confined processes keep the host user's other
privileges. Project setup and acceptance checks keep their previous unconfined behaviour (setup may
need the network), so use trusted repositories and configured check commands. Existing test changes
still require independent review. The engine does not claim that code never reaches a supervisor's
cloud session.

No automatic commit, merge or production promotion occurs. Approval and application are separate.
No product process reads laboratory reports to decide how to execute a task.
