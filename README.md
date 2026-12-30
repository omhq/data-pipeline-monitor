# Data Pipeline Monitor

Lightweight data observability for AWS pipelines.

Data Pipeline Monitor watches your data pipelines and tells you when something looks
wrong. You describe a healthy pipeline in YAML. It checks your logs and files on
AWS and records what it finds:

- **good**: the data arrived and looks right
- **warning**: something looks off, or could not be checked
- **bad**: data is missing or wrong, or a log shows a failure

It can email you when data is bad. You don't need to change your pipelines.

```mermaid
flowchart LR
    aws["Your logs and files"] --> engine["Data Pipeline Monitor"]
    yaml["Your YAML"] --> engine
    engine --> events["Good, warning,<br/>and bad events"]
    events --> email["Email alerts"]
    events -.->|optional| hermes["Hermes AI agent<br/>explains problems"]
```

You can also turn on Hermes, an AI agent that investigates warning and bad
events and suggests what to do next. It is off by default.

## Quick start

You need Docker, Make, the AWS CLI, and an AWS profile that can read your
pipeline's logs and files. On your computer:

```bash
mkdir -p .local/monitor/config
cp access.example.yaml .local/monitor/config/access.yaml
cp infra/pipelines/s3-sqs-lambda/pipelines.yaml .local/monitor/config/
```

Fill in your AWS account, bucket, and log group in `access.yaml`. Then start:

```bash
make up AWS_PROFILE=YOUR_PROFILE
```

See what it found:

```bash
make status
make events
```

`make down` stops it. Your data is kept.

Next, [tell it what healthy looks like](docs/OBSERVATION_CONFIG.md).

## Guides

- [Setup](docs/SETUP.md): run it on your computer or on AWS
- [Configuration](docs/OBSERVATION_CONFIG.md): write your YAML
- [Daily use](docs/OPERATIONS.md): start, stop, read events, fix common problems
- [How it works](docs/ARCHITECTURE.md): the main parts and limits
- [Tracking engine](docs/ENGINE.md): follow things through a pipeline (new, not
  connected yet)
- [Nodes](docs/NODES.md): read logs, databases, or anything else (new, not
  connected yet)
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
