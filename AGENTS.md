# Active instructions

Owen is the local software execution engine, not the laboratory.
Read README.md and docs/CONTRACT.md. These replace all historical card workflows.
Do not load archived experiments or old memories as operational instructions.

Supervisors provide goals, context and observable acceptance. Workers choose and write the
implementation and tests. Never turn a failed delegation into source code dictated in a task.
Guidance goes only through `owen continue --note` on a checkpoint or needs_input, recorded with
its author; code written by the supervisor, if any, is declared as the supervisor's contribution.
A failed task gets a diagnosis and a bounded decision; costs of failures stay with that task.

Keep production independent of owen-lab: no imports, benchmark defaults, automatic promotions,
project-specific paths or model preferences derived from old notes. Model/backend/harness choices
are a complete profile in profiles.toml, resolved by the engine.

Use Python 3.11+ and the standard library. Run meaningful engine tests after changes.
Tests may launch short local fixture processes and Git in temporary directories; no model,
network request, dependency install or GPU load is part of the unit suite.
Never call Owen recursively when implementing a task inside its worker workspace.

A passing check is not independent review or a claim of frontier savings.
Preserve concurrent work. Do not commit unless the user has authorized it.
