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

Give each task an independently reviewable outcome. Run existing checks expected to pass
on the unchanged base before using them to judge a patch. A check for the new behavior
may fail on the base. For visual work, give the worker a text description of the observable
result and review the render yourself when the active profile only accepts text.

Required fields are goal (nonempty text) and checks (nonempty list of commands, either
in the task or in external project defaults). Optional fields are acceptance, context,
allowed_paths, protected_paths, setup and allow_empty. Set the boolean allow_empty to true
for an explicitly verification-only task. By default a task requires a nonempty patch.
Agent instruction files and directories are always
protected. The request can add protected paths and restrict allowed paths.
Project setup commands run only when explicitly configured; the engine does not install tools
or download model weights automatically. Managed runtimes use offline model loading.
Use explicit setup to stage prepared project dependencies and check essential tools before inference.
Register recurring preparation with `owen configure-project --setup COMMAND` alongside the checks.
Stage dependencies from a prepared environment keyed by the project's lockfile and runtime
version. Keep the versioned checkout clean and keep mutations in the task's own copy.

An already running server is reused only by an explicitly unmanaged profile; the engine does not infer its settings from its model name.

The source repository must have a commit and be clean. The engine clones its recorded commit;
uncommitted source work is refused rather than silently omitted.

## Commands

| Command | Behavior |
|---|---|
| owen submit --repo PATH --request task.json | Accept a task and return its ID immediately |
| owen run --repo PATH --request task.json | Execute synchronously and return JSON |
| owen status [TASK] | Read current or final task state (default: newest task) |
| owen wait [TASK] --timeout SECONDS | Wait without spending supervisor dialogue turns |
| owen cancel TASK | Request cancellation, including queued tasks |
| owen events [TASK] | Read structured progress events |
| owen list / watch [TASK] / stats | Human views: tasks, live progress, time and tokens |
| owen configure-project --repo PATH --check COMMAND | Register external check defaults; repeat --check for multiple commands |
| owen review TASK --decision approve --note TEXT | Record the supervisor's review |
| owen apply TASK | Apply an approved patch only if the source is unchanged and clean |
| owen profiles | Inspect the complete selected profile |
| owen doctor | Inspect prerequisites without starting a model |
| owen resource --label LABEL -- COMMAND | Run a local workload under the shared resource lock |
| owen resource-status | Inspect the shared resource lock |
| owen adopt candidate.toml | Explicitly adopt a validated candidate profile |
| owen rollback | Restore the saved previous profile |

The older `llm-dev` command is a compatibility alias for `owen`: installed alongside Owen,
both share exactly the same configuration, saved tasks, active profile and GPU queue.
Existing configuration paths, LLMDEV_ environment variables, the Python package name and the
response schemas are unchanged.

The global --state option chooses a task/artifact directory. Production and laboratory use
different state directories. An explicitly supplied --profile-file is an experimental override;
it never changes production. An OS-held resource lock is shared across namespaces through the
installed engine; LLMDEV_RESOURCE_LOCK can choose another common path.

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
needs_input, awaiting_review, approved, rejected, failed, cancelled and interrupted.
Progress is local; supervisors need not poll repeatedly or read a full transcript. Normal replies are compact; --details on run/submit/status/wait includes full measurement records for the laboratory.

awaiting_review means the configured checks, path/commit policy and patch requirement passed. It is not approval,
proof of complete correctness or proof that delegation was efficient. A nonzero harness exit
is recorded separately and must be considered in review.
The final worker report can return questions; missing structured reporting is marked unavailable.

For failed tasks, a diagnostic failure_code may be present:

| Code | Supervisor action |
|---|---|
| no_changes | Inspect the outcome and narrow the goal if needed. Green checks alone are insufficient. |
| setup_failed | Check the failed command and `artifacts.setup_logs` before using the worker. |
| exploration_limit | Inspect the diagnosis and choose whether to revise the brief or handle the task directly. |
| vision_unavailable | Provide the visual requirement in text or use a profile that accepts images. |
| timeout | Check the logs for the phase that hit its budget. |
| timeout_with_patch | Retrieve artifacts.patch and rerun acceptance from the recorded base before deciding whether to use the partial work. |

patch_available indicates that the engine confirmed a nonempty exported patch. A failed
task cannot be approved or applied by the engine, even when it left a patch.
Cancellation also reports whether it left a patch. `failure_phase` gives the phase reached and
`queue_s` is measured separately from the interval reported by `execution_s`, which includes it.

On a clean workspace, for an OpenCode task that requires a patch, Owen checks for exploration
without changes after 480 seconds and 18 completed tool calls. The profile field
`exploration_timeout_s` sets the elapsed threshold. Set it to zero to disable the check.
With a text-only runtime profile, Owen configures OpenCode's read tool to keep image and PDF
attachments out of the model session. Generated media can be inspected independently. `owen doctor`
reports known image support as false for a language-only profile and null when unverified.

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
