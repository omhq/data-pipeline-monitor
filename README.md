# Hermes Data Reliability

Describe a healthy data pipeline in YAML and get an event when reality differs.
A monitoring engine collects existing logs, applies your match rules, and checks
scheduled deliveries. Every result becomes a good, warning, or bad event in one
event pool. No pipeline changes are needed.

Hermes Agent is optional. When you enable it, it reads warning and bad events
from the pool, investigates with scoped read-only tools, and proposes a next step
for you to review. Monitoring works the same with Hermes on or off.

```mermaid
flowchart LR
    yaml["Your YAML<br/>sources, rules, expectations"] --> engine
    aws["CloudWatch Logs<br/>CloudTrail, S3"] --> engine["Monitoring engine"]
    engine --> pool[("Event pool<br/>good, warning, bad")]
    pool --> events["labctl events"]
    pool -.->|"when enabled"| hermes["Hermes Agent<br/>investigations, chat, reports"]
```

## Quick start

For a local runtime, follow [local Docker setup](docs/SETUP.md#local-docker-runtime),
create `.local/runtime.yaml` from `runtime.example.yaml` with your approved
resources, then run on your local machine. You need Docker with Compose v2,
Make, and AWS CLI v2; local Python and `.venv` are optional:

```bash
make configure AWS_PROFILE=YOUR_PROFILE
make up
```

`make up` stays in the foreground and streams startup and service logs. After
startup completes, open another terminal in the repository root to check the
services and list events:

```bash
make status
make events
```

Press Ctrl+C in the first terminal to stop the local runtime host.

To add investigations and chat, set `hermes_enabled: true` in
`.local/runtime.yaml`, repeat the two commands above, then run `make login` and
`make chat`.

The container runs the same installer and services as EC2. It reads your
approved AWS resources using your selected profile; Terraform is optional.
Saved state stays in local Docker volumes.

For a new lab, follow [setup and deployment](docs/SETUP.md). For an existing
lab, use the [operations guide](docs/OPERATIONS.md) to find the current address
and connect from your local machine. Then run **on the runtime host**:

```bash
sudo labctl start
sudo labctl status
sudo labctl events
```

Use `sudo labctl pause` to pause monitoring and any investigations. Synthetic data generation
has a [separate control](docs/OPERATIONS.md#pause-or-resume-synthetic-data-generation).

## Guides

- [Architecture](docs/ARCHITECTURE.md) — component responsibilities, events, data flow, and the optional agent.
- [Observation configuration](docs/OBSERVATION_CONFIG.md) — log sources, match rules, delivery expectations, and events.
- [AWS access and tools](docs/ACCESS.md) — authorization and evidence boundaries.
- [Recovery](docs/RECOVERY.md) — backups, restore, and runtime image changes.
- [Evaluations](docs/EVALUATION.md) — reproducible scenarios and verification.

## Development

Run from the repository root on your local machine. Docker supplies Python
3.14 and all project dependencies; no local Python environment is required:

```bash
make check
make test
make format
```

`make check` validates formatting, lint, and Python compilation. `make test`
runs the test suite. Both use disposable containers without AWS credentials,
network access, or runtime volumes. `make format` uses a disposable container
to format and fix lint in your checkout. Review its changes with `git diff`.

For an ad hoc command with the same dependencies, use
`make dev ARGS="python --version"` or `make dev ARGS=bash`. This rebuilds the
source snapshot and runs in the same isolated environment as tests.

For VS Code completion and type checking, you can optionally install Python
3.14 and create a local environment with all project and development dependencies:

```bash
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Open the repository root in VS Code and select `.venv/bin/python` with
**Python: Select Interpreter**. The source packages are available from the
workspace; `requirements.txt` installs their external dependencies and test
tools. Use a Pylance/Pyright version that supports Python 3.14. Type checking
targets Linux, the deployment platform. Make commands do not use this environment.
