# Architecture

Supervisor → public CLI/JSON → task engine → harness → local runtime.
The engine returns progress, questions, checks and a patch to the supervisor.
Review and explicit application finish the task. A stop never discards work: budgets and
requested stops end in review or in a checkpoint that the supervisor continues in the same
worker session, and every reviewed patch is verified on a fresh clone of the base commit.

The engine owns workspaces, task state, profile resolution, the bounded-concurrency task queue
(one task by default; `max_concurrent_tasks` of the active production profile) and process
lifecycle. Harness adapters own their command/report formats. Runtime adapters own model startup
and identity checks. Storage is atomic JSON plus an append-only event stream, with OS-held locks.
This is sufficient for a single-Mac worker queue; no distributed scheduler is introduced.

Owen Lab is another repository (owen-lab). Its dependency points one way: lab → public Owen engine.
Its task bank, scout, candidate profiles, measurements and historical experiments are not
production instructions. A lab result can propose a profile; explicit adopt/rollback controls
the production choice.

CLI and JSON are the first presentation layer. A dashboard can display the same task states,
events, artifacts, configuration and adoption actions without duplicating engine decisions.
