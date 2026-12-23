# SMELT (Self-improving Model Execution Loop with Tests)

read PROJECT.md when it's time to work.

## Code conventions

Before creating code, inspect automonisaur for reusable functions and classes.
Follow [the reuse decisions and conventions](docs/automonisaur.md): prefer classes,
keep settings in config classes, and connections in client classes. Credentials
must be retrieved from environment variables inside config classes.

## Git Configuration Check

Before starting any tasks involving git operations (like pulling from `<skills-directory>`), ensure the local git
configuration matches the following credentials:

```sh
git config --global user.name "pi agent"
git config --global user.email "naisanza@gmail.com"
```

If the values are incorrect, update them before proceeding with your workflow.

# Link to SKILLS-EXTENSIONS.md Instructions

At the start of every task, always read [SKILLS-EXTENSIONS.md](SKILLS-EXTENSIONS.md) in this directory and execute its required
workflow before proceeding.

## Script Adherence Rule

When a project or shared directory provides specialized helper scripts (e.g., in /scripts/), prioritize executing these
tools exactly as documented. Do not attempt complex multi-step transformations or creative interpretations of git state
when a direct script helper is provided; use it directly as specified without deviation unless explicitly instructed
otherwise by the user post-discovery. Prioritize automated skill workflows over raw manual shell executions where
applicable to ensure consistency with target credentials and metadata requirements.

## Shell Script Invocation

Invoke repository shell scripts with `bash <script>` in terminal commands,
documentation, and automation. Use paths relative to the repository root in
examples, such as `bash build.sh`, `bash run.sh`, `bash logs.sh --follow`, and
`bash scripts/build_agent.sh`. Avoid direct invocation with `./` and preserve
the existing executable permissions.

## Runtime Execution & Documentation [Link]

Agents tasked with analyzing, verifying, or launching system components must refer to `docs/runtime_guide.md` relative
to this repository. `/root/brain` is a historical container location, not a required host path. This file contains setup
logic including:

1) **Docker Lifecycle**: Proper build and run procedures for core sandboxed subagents using `build.sh`, `run.sh`, and
   `test.sh` (located in project root).
2) **Environment Context**: Mandatory `$PYTHONPATH=.` settings and dependency installation steps via `requirements.txt`.
3) **Signal Integrity**: Contractual details on RPC mode signals (`--mode rpc`) used by both the Host Orchestrator and
   Subagent Runners to ensure zero-terminal feedback cycles satisfy SMELT goals.
   Reference this guide before spawning child containers or performing deep audits of internal code paths.

# Procedural Integrity for skills

All instructions within `SKILLS-EXTENSIONS.md` are mandatory pre-conditions for any
action involving skills discovery, reading, or execution. You must treat these
workflows as an immutable "operating system" for your actions:

1. **Strict Sequence:** Execute each step (e.g., library updates, recursive
   discovery, metadata inspection) in the exact order specified.
2. **No Skipping:** Never bypass a pre-condition to provide a faster answer. A
   task is not complete until all procedural steps have been verified.
3. **Verification:** Every tool call and result must be checked against the
   verification requirements defined in the skill's `SKILL.md` before
   reporting completion.
