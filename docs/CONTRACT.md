# Supervisor contract

This is the active contract. Historical cards, experiment notes, remembered model preferences
and archived guides do not change it.

## What the supervisor supplies

A task is a JSON file with a natural-language goal and acceptance description.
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

An already running server is reused only by an explicitly unmanaged profile; the engine does not infer its settings from its model name.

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

For visual work, give the worker the scene or timecode, what should look different and what must
remain visible or unchanged. Prepare a quick render and use identical camera and render settings
for the before-and-after comparison. If the task requires the worker to inspect an image, use a
profile whose image input has been verified end to end. A text-only worker can use a written
description and textual checks while the supervisor reviews the rendered artifact independently.
Where the output must stay unchanged, a check that renders those frames and compares them
numerically with the base commit lets the worker catch a regression without seeing images.
When essential evidence is unavailable, the worker should report the missing prerequisite promptly.

## Commands

| Command | Behavior |
|---|---|
| owen submit --repo PATH --request task.json | Accept a task and return its ID immediately |
| owen run --repo PATH --request task.json | Execute synchronously and return JSON |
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
| owen apply TASK | Apply an approved patch only if the source is unchanged and clean |
| owen profiles | Inspect the complete selected profile |
| owen doctor | Inspect prerequisites without starting a model |
| owen resource --label LABEL -- COMMAND | Run a local workload under the shared resource lock |
| owen resource-status | Inspect the shared resource lock |
| owen adopt candidate.toml | Explicitly adopt a validated candidate profile |
| owen rollback | Restore the saved previous profile |

Owen keeps its configuration in ~/.config/owen and its tasks in ~/.local/state/owen. Environment
variables start with OWEN_ and the worker's final line starts with OWEN_RESULT.

The global --state option chooses a task/artifact directory. Production and laboratory use
different state directories. An explicitly supplied --profile-file is an experimental override;
it never changes production. An OS-held resource lock is shared across namespaces through the
installed engine; OWEN_RESOURCE_LOCK can choose another common path.

## Waiting for execution

After submission, follow the returned task ID with `status`, `watch`, or `wait`.
A task can start as `queued` and move to `waiting_for_resource` before execution.
The engine serializes participating GPU workloads across development and laboratory
state directories. Tasks run in submission order within their class; normal jobs go ahead
of waiting experimental jobs. `list` shows the tasks and their states; the display order
is independent of dispatch.

A render run as part of a managed task shares its execution slot. Keep it attached
to that task until it finishes. Work launched independently of Owen can still use
the GPU. The lab decides which measurements are suitable for comparison.

## Results and decisions

Task states include queued, waiting_for_resource, preparing, starting_model, running, checking, finalizing,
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
| vision_unavailable | Provide the visual requirement in text or use a profile that accepts images. |
| timeout | Check the logs for the phase that hit its budget (outside the worker phase). |
| timeout_with_patch | As timeout, with a patch left outside the worker phase; rerun acceptance before use. |

patch_available indicates that the engine confirmed a nonempty exported patch. A failed
task cannot be approved or applied by the engine, even when it left a patch.
Cancellation also reports whether it left a patch. `failure_phase` gives the phase reached and
`queue_s` is measured separately from the interval reported by `execution_s`, which includes it.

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

supervisor_usage holds frontier tokens attributed from local Claude Code and Codex transcripts
that name the task: from the human turn that led to its first mention to its last mention.
It is refreshed at review, apply and stats. Tasks handled together share responses
(shared_with); summaries count each response once. Subagent transcripts and work after the last
mention are not counted. No savings are claimed without a comparison against the same work done
directly.

## Boundaries

The worker receives a clean HOME/configuration directory and no inherited cloud API credentials.
It retains the project's own instructions. A Git clone and clean configuration are not an OS
security sandbox: the process executes with the host user's filesystem permissions. Use trusted
repositories and configured check commands. Existing test changes still require independent review.
The engine does not claim that code never reaches a supervisor's cloud session.

No automatic commit, merge or production promotion occurs. Approval and application are separate.
No product process reads laboratory reports to decide how to execute a task.
