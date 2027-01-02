# How it works

Data Pipeline Monitor does four things, over and over:

1. **Read** what is new in your logs, files, and databases.
2. **Connect** each record to the file, order, or other thing it is about.
3. **Judge** every thing by your rules, and save a good, warning, or bad event.
4. **Alert** you by email when something is bad, if you turned that on.

```mermaid
flowchart LR
    places["Logs, files,<br/>databases"] -->|"connectors<br/>and readers"| nodes["Nodes"]
    nodes -->|records| engine["Tracking engine"]
    yaml["Live definitions"] --> engine
    engine --> events[("Events")]
    events --> you["make events"]
    events --> email["Email alerts"]
```

It is one program in one container, and it works the same on your computer and on EC2.
It looks every 15 seconds. If one step fails, it still does the others.

The [engine](ENGINE.md) knows nothing about files, AWS, or databases. Each
[node](NODES.md) is configuration that joins two parts: a connector, which knows where
and with what access, and a reader, which knows how to ask.

Python in a definition runs in its own process, which gives up files, network, and
programs before it starts. The Linux kernel enforces this, so the container needs no
added rights.

| Where | What is there |
| --- | --- |
| `/access` | Your connectors, which say what may be read. The monitor can't change them. |
| `/config` | Your `settings.yaml` and sign-ins. The monitor can't change them. |
| `/data` | Definitions, events, and what each definition has seen so far. Kept when you update. |

On EC2, it also tells AWS once a minute that it is healthy. If that stops, AWS emails
you.

## Events

Each event has a level, a pipeline, a rule, the thing it is about, a short message,
and a trace of what happened to that thing.

- The same problem is not reported twice. A late file gets one bad event, then
  one good event when it arrives.
- If a node can't be read, nothing is called missing. The monitor reports the node.
- Events are kept for seven days, or longer if a rule waits longer.
- No events does not mean all is well. Use `make status` to check that the
  monitor itself is running.

## Hermes

Hermes is optional. It is moving to its own containers, and for now it
[runs separately](SETUP.md#hermes) with older checks of its own. When on, it:

1. Reads new warning and bad events, starting with the last 24 hours.
2. Looks at approved logs and files to find the cause.
3. Writes a report with its evidence, what it is unsure about, and a next step.

You can also ask it questions with `make hermes-chat`. Hermes only reads. It never
fixes or changes anything. If it stops, monitoring carries on.

## Limits

| What | Limit |
| --- | --- |
| Check for new work | About every 15 seconds |
| One read of a node | 1 minute, then it tries a shorter time |
| One definition | 64 pipelines, with 64 rules each |
| Longest wait in a rule | 31 days |
| Files it looks inside | 20 MB each |
| Python in a node | 512 MB of memory, and 200 questions per read |
| Hermes investigations | 3 an hour, and 3 tries per problem |
| One Hermes investigation | About 3 minutes |

When less than 1 GB of disk is free, the monitor reports a problem.

## Where the code lives

| Folder | Job |
| --- | --- |
| `engine/` | Follows things and judges the rules |
| `connectors/` | Where to look, and what access was approved: AWS, Snowflake, SQLite, websites |
| `readers/` | How to ask: logs, files, SQL, commands, Python, schedules |
| `nodes/` | Joins the two, and brings records to the engine |
| `monitor/` | Definitions, alerts, status, commands, and the MCP tools |
| `collector/` | Runs AWS CLI commands, and reads logs for Hermes |
| `observations/` | Shared helpers, file checks, and stored logs for Hermes |
| `aws_access/` | Signs in to AWS |
| `legacy_monitor/` | The older checks, kept only for Hermes until it moves |
| `investigator/` | Hermes, and its older container |
| `incidents/` | Hermes work queue |
| `tool_boundary/` | Controls what Hermes can read |
| `pipeline/` | Code for the mock pipelines in `infra/pipelines` |
| `deploy/` | Puts the monitor on EC2, backs it up, and restores it |
| `infra/` | Terraform for the EC2 server and the mock pipelines |

The first eight never depend on the Hermes code or the older checks.

### Adding to it

- **New system or way to read:** add a [connector or reader](NODES.md#adding-your-own)
  and no new kind of node.
- **New kind of rule:** add a condition in `engine/rules.py` and its settings in
  `engine/definition.py`.
- **New MCP tool:** add it to `monitor/tools.py`. `monitor/mcp.py` only speaks the
  protocol.
- **New Hermes tool:** add a service in `tool_boundary/services/`, list it in
  `tool_boundary/registered.py`, and add its plugin in `investigator/tools/`.
