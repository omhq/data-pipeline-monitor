# Data Pipeline Monitor

Lightweight data observability for AWS pipelines.

Data Pipeline Monitor watches your data pipelines and tells you when something looks
wrong. You describe a healthy pipeline in YAML. It follows each file, order, or report
through your logs, S3 files, and databases, and records what it finds:

- **good**: it arrived and looks right
- **warning**: something looks off, or could not be checked
- **bad**: it is late, missing, or wrong, or a step failed

It can email you when data is bad. You don't need to change your pipelines.

```mermaid
flowchart LR
    aws["Your logs, files,<br/>and databases"] --> engine["Data Pipeline Monitor"]
    yaml["Your YAML"] --> engine
    engine --> events["Good, warning,<br/>and bad events"]
    events --> email["Email alerts"]
```

Hermes, an optional AI agent, can investigate problems and suggest what to do next. For
now it [runs separately](docs/SETUP.md#hermes), with older checks of its own.

## Quick start

You need Docker, Make, the AWS CLI, and an AWS profile that can read your
pipeline's logs and files. On your computer:

```bash
mkdir -p .local/monitor/config
cp access.example.yaml .local/monitor/config/access.yaml
```

Fill in your AWS account, log groups, and S3 folders in `access.yaml`. Then start:

```bash
make up AWS_PROFILE=YOUR_PROFILE
```

Next, [describe your pipeline](docs/ENGINE.md) in a YAML file. Save it as a draft, try it
on past data, and make it live:

```bash
make draft NAME=orders FILE=orders.yaml
make try NAME=orders
make publish NAME=orders
```

See what it found:

```bash
make status
make events
```

`make down` stops it. Your data is kept.

## Guides

- [Setup](docs/SETUP.md): run it on your computer or on AWS
- [Describe a pipeline](docs/ENGINE.md): things, events, links, and rules
- [Sources](docs/NODES.md): read logs, files, databases, or anything else
- [Daily use](docs/OPERATIONS.md): start, stop, read events, fix common problems
- [How it works](docs/ARCHITECTURE.md): the main parts and limits
- [Access and safety](docs/ACCESS.md): what it can read on AWS
- [Backup and recovery](docs/RECOVERY.md): save, restore, and upgrade
- [Hermes checks](docs/OBSERVATION_CONFIG.md): the older YAML that Hermes still uses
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
