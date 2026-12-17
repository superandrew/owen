# Current state

The product is Owen, a local task executor, with the separate Owen Lab repository (owen-lab).
Operational instructions: README.md, docs/CONTRACT.md and profiles.toml only.
No historical benchmark or discussion is a production routing policy.

The selected profile uses the already installed Qwen4 Unsloth/Splash/OpenCode combination as a
provisional starting point. Adoption is explicit; superiority and frontier savings are unproven.

Available: synchronous/background tasks, isolated Git clones, clean worker configuration, an
OS sandbox for the worker phase (macOS: network to the local machine only, the user's home and its
credential stores unreadable, writes confined to the task folder; a task whose sandbox cannot be
applied fails instead of running unconfined),
bounded attempts and processes, frozen inputs, progress, questions, checks, patches, review,
application and reversible profile adoption. Stops keep the work: a time budget or a requested
checkpoint ends in review or in a checkpoint that continues in the same worker session, with the
supervisor's note recorded. Every patch in review passed setup and checks on a fresh clone.
No automatic source commit or merge.

Limits: source must be clean; the worker OS sandbox is macOS-only and setup and acceptance checks
run unconfined as before; no native GPU peak or generation-speed measurement;
structured usage depends on the harness's report schema; a task whose engine process died
(interrupted) requires explicit resubmission; continue needs the OpenCode harness. Existing models and harnesses must already be installed.
