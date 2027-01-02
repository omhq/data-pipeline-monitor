# Data Pipeline Monitor

Know when your data is late, missing, or wrong.

Data Pipeline Monitor works with any kind of pipeline. It follows each thing that moves
through yours, such as an order, a message, a report, or a file, from where it starts to
where it should end up. If each step leaves a trace somewhere, it can be monitored. You
don't need to change your pipelines.

**An AI can run all of it.** Tell it what healthy looks like in your own words. Through
[MCP](https://modelcontextprotocol.io), it looks at your real data, writes the rules, tests
them on the past, and makes them live. You only decide what it may read.

```mermaid
flowchart TB
    subgraph places["Where your data leaves a trace"]
        direction TB
        logs["Logs"]
        databases["Databases"]
        files["Files"]
        queues["Queues and metrics"]
        code["Anything Python<br/>can work out"]
    end

    person["You"] -->|"say what healthy means"| ai["Your AI app<br/>(through MCP)"]
    ai -->|"draft, try, publish"| definition["Definition<br/>(YAML)"]
    places -->|"connectors and readers"| nodes["Nodes<br/>what each place<br/>says happened"]
    nodes -->|"records"| engine["Engine<br/>follows each thing<br/>and checks your rules"]
    definition -->|"what healthy looks like"| engine
    engine --> events["Events<br/>good, warning, or bad"]
    events -->|"what it found"| ai
    events -->|"only bad and fixed"| email["Email"]
```

- A **definition** is a YAML file that says what healthy looks like. Your AI writes it, or
  you can.
- **Nodes** are the places in your pipeline that say what happened. Each one is only
  configuration: a **reader** says how to ask (logs, SQL, files, a command, or your own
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

For example, you say "every order must reach the warehouse within 20 minutes", and the
definition gets this rule:

```yaml
rules:
  reached_the_warehouse: {after: placed, expect: stored, within: 20m}
```

The same few kinds of rule fit very different pipelines:

| Pipeline | What you could say |
| --- | --- |
| Orders | Every order is in the warehouse within 20 minutes |
| Queue | As many rows were saved as messages were sent |
| Daily report | It is ready by 9:00 every weekday |
| Batch job | Every job that starts also finishes, and none fails |
| File import | Every file is loaded, with at least 1,000 rows |

### What it can read today

| Where | How |
| --- | --- |
| AWS | CloudWatch logs, S3 files, and read-only commands for anything else, such as queues and metrics |
| Databases | SQL on Snowflake and SQLite |
| Websites and APIs without a sign-in | A small piece of Python in the definition |

Anything else needs a [new connector](docs/NODES.md#adding-your-own). The engine stays the
same.

## Quick start

You need Docker, Make, the AWS CLI, and an AWS profile. On your computer:

```bash
mkdir -p .local
cp connector.example.yaml .local/aws.yaml
```

In `aws.yaml`, list the [places it may read](docs/NODES.md#connectors). Then save it and
start:

```bash
make connect NAME=aws FILE=.local/aws.yaml
make up AWS_PROFILE=YOUR_PROFILE
```

`make down` stops it. Your data is kept.

### Let your AI do the rest

Connect an AI app that supports MCP. For Claude Code, run this in the project folder:

```bash
claude mcp add pipeline-monitor -- make -sC "$PWD" mcp
```

Then ask for what you want:

> Watch our orders. Each one is logged when it is placed, and must be in the warehouse
> within 20 minutes. Test it on the last 6 hours, then publish it.

Later, ask "What went wrong today?" or "Allow 30 minutes instead."

The AI can only use the connectors you saved, and can't change them. It
sees the records it reads, so approve only what you are happy to share with it. Your AI
app can ask you before it publishes. See [all the tools](docs/OPERATIONS.md#let-an-ai-do-it)
and [what an AI can do](docs/ACCESS.md#what-an-ai-can-do).

### Or do it yourself

[Describe your pipeline](docs/ENGINE.md) in a YAML file. Then save it as a draft, try it on
past data, make it live, and see what it found:

```bash
make draft NAME=orders FILE=orders.yaml
make try NAME=orders
make publish NAME=orders
make events
```

## Guides

- [Setup](docs/SETUP.md): run it on your computer or on AWS
- [Describe a pipeline](docs/ENGINE.md): things, events, links, and rules
- [Nodes](docs/NODES.md): read logs, files, databases, or anything else
- [Daily use](docs/OPERATIONS.md): start, stop, connect an AI, fix common problems
- [How it works](docs/ARCHITECTURE.md): the main parts and limits
- [Access and safety](docs/ACCESS.md): what it can read, and what an AI can do
- [Backup and recovery](docs/RECOVERY.md): save, restore, and upgrade
- [Hermes checks](docs/OBSERVATION_CONFIG.md): the older YAML that Hermes still uses
- [Testing Hermes](docs/EVALUATION.md): try it on known failures

Hermes is a separate, optional AI agent that investigates problems. You don't need it to use
your own AI. For now it [runs on its own](docs/SETUP.md#hermes), with older checks of its own.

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
