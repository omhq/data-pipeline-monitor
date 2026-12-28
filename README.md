# Pipeline Monitor

Pipeline Monitor watches your data pipelines and tells you when something looks
wrong. You describe a healthy pipeline in YAML. It checks your logs and files on
AWS and records what it finds:

- **good**: the data arrived and looks right
- **warning**: something looks off, or could not be checked
- **bad**: data is missing or wrong, or a log shows a failure

You don't need to change your pipelines.

```mermaid
flowchart LR
    aws["Your logs and files"] --> engine["Pipeline Monitor"]
    yaml["Your YAML"] --> engine
    engine --> events["Good, warning,<br/>and bad events"]
    events -.->|optional| hermes["Hermes AI agent<br/>explains problems"]
```

You can also turn on Hermes, an AI agent that investigates warning and bad
events and suggests what to do next. It is off by default.

## Quick start

You need Docker, Make, the AWS CLI, and an AWS profile that can read your
pipeline's logs and files. On your local machine:

```bash
mkdir -p .local
cp runtime.example.yaml .local/runtime.yaml
```

Fill in your AWS account, region, bucket, and log group in `.local/runtime.yaml`.
Then start:

```bash
make configure AWS_PROFILE=YOUR_PROFILE
make up
```

In a second terminal, see what it found:

```bash
make status
make events
```

Press Ctrl+C in the first terminal to stop. Your data is kept.

Next, [tell it what healthy looks like](docs/OBSERVATION_CONFIG.md).

## Guides

- [Setup](docs/SETUP.md): run it locally or on AWS, and turn on Hermes
- [Configuration](docs/OBSERVATION_CONFIG.md): write your YAML
- [Daily use](docs/OPERATIONS.md): start, stop, read events, fix common problems
- [How it works](docs/ARCHITECTURE.md): the main parts and limits
- [Access and safety](docs/ACCESS.md): what it can read on AWS
- [Backup and recovery](docs/RECOVERY.md): save, restore, and upgrade
- [Testing Hermes](docs/EVALUATION.md): try it on known failures

## Development

These run in Docker, so you don't need Python installed:

```bash
make check
make test
make format
```

For editor support, you can create a Python 3.14 environment:

```bash
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```
