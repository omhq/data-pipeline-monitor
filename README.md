# Data Pipeline Monitor

Know when your data is late, missing, or wrong.

Data Pipeline Monitor follows each file, order, or report through your pipeline, from
where it starts to where it should end up. You describe what healthy looks like in
YAML. You don't need to change your pipelines.

```mermaid
flowchart TB
    subgraph places["Where your data leaves a trace"]
        direction TB
        logs["Logs"]
        files["S3 files"]
        databases["Databases"]
        code["Anything Python<br/>can work out"]
    end

    author["You or an AI"] -->|"draft, try, publish"| definition["Definition<br/>(YAML)"]
    places -->|"connectors and readers"| nodes["Nodes<br/>what each place<br/>says happened"]
    nodes -->|"records"| engine["Engine<br/>follows each thing<br/>and checks your rules"]
    definition -->|"what healthy looks like"| engine
    engine --> events["Events<br/>good, warning, or bad"]
    events --> commands["make events"]
    events -->|"only bad and fixed"| email["Email"]
```

- **Nodes** are the places in your pipeline that say what happened. Each one is only
  configuration: a **reader** says how to ask (logs, files, SQL, a command, or your own
  code), and a **connector** says where, and with what access.
- The **engine** connects the records about the same thing, even when it splits or
  merges. It knows nothing about AWS or files, so a new pipeline needs new YAML, not
  a new engine.
- **Events** say what it found:

| Event | Meaning |
| --- | --- |
| good | It arrived and looks right |
| warning | Something looks off, or could not be checked |
| bad | It is late, missing, or wrong, or a step failed |

For example, this says that every file must be loaded within 20 minutes:

```yaml
rules:
  reached_the_end: {after: landed, expect: loaded, within: 20m}
```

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

Or [let an AI do all of that](docs/OPERATIONS.md#let-an-ai-do-it) through MCP.

See what it found:

```bash
make status
make events
```

`make down` stops it. Your data is kept.

## Guides

- [Setup](docs/SETUP.md): run it on your computer or on AWS
- [Describe a pipeline](docs/ENGINE.md): things, events, links, and rules
- [Nodes](docs/NODES.md): read logs, files, databases, or anything else
- [Daily use](docs/OPERATIONS.md): start, stop, read events, fix common problems
- [How it works](docs/ARCHITECTURE.md): the main parts and limits
- [Access and safety](docs/ACCESS.md): what it can read on AWS
- [Backup and recovery](docs/RECOVERY.md): save, restore, and upgrade
- [Hermes checks](docs/OBSERVATION_CONFIG.md): the older YAML that Hermes still uses
- [Testing Hermes](docs/EVALUATION.md): try it on known failures

Hermes is an optional AI agent that investigates problems. For now it
[runs separately](docs/SETUP.md#hermes), with older checks of its own.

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
