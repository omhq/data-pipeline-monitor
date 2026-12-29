# How it works

Pipeline Monitor does three things, over and over:

1. **Collect** new logs from AWS.
2. **Check** them against your rules, and check that expected data arrived
   and looks right.
3. **Record** the result as a good, warning, or bad event.

```mermaid
flowchart LR
    logs["AWS logs"] --> collect["Collect"]
    collect --> rules["Log rules"]
    collect --> checks["Delivery checks"]
    files["S3 files"] --> checks
    rules --> pool[("Events")]
    checks --> pool
    pool --> you["labctl events"]
    pool -.->|optional| hermes["Hermes"]
    hermes -.-> reports["Reports and email"]
```

Each part runs on its own timer. If one fails, the others keep going. It runs on
an EC2 server or in Docker on your local machine, and works the same way in both.

## Events

Each event has a level, the pipeline or log it is about, a short summary, and the
details behind it.

- The same problem is not reported twice. A late file gets one bad event, then
  one good event when it arrives.
- Events are kept for seven days.
- No events does not mean all is well. Use `labctl status` to check that the
  monitor itself is running.

## Hermes

Hermes is optional. When on, it:

1. Reads new warning and bad events, starting with the last 24 hours.
2. Looks at approved logs and files to find the cause.
3. Writes a report with its evidence, what it is unsure about, and a next step.

You can also ask it questions with `labctl chat`. Hermes only reads. It never
fixes or changes anything. If it stops, monitoring carries on.

## Limits

| What | Limit |
| --- | --- |
| Check for new work | About every 15 seconds |
| Stored logs | 7 days, up to 200,000 records or 256 MiB |
| Stored events | 7 days, up to 300,000 |
| Expected deliveries | 8 pipelines, 12,000 checks a day |
| Files it looks inside | 20 MB each |
| Hermes investigations | 3 an hour, and 3 tries per problem |
| One Hermes investigation | About 3 minutes |

When storage is full, the monitor reports a problem instead of deleting data early.

## Where the code lives

| Folder | Job |
| --- | --- |
| `collector/` | Reads logs from AWS |
| `observations/` | Stores logs |
| `monitor/` | Rules, checks, and events |
| `aws_access/` | Signs in to AWS |
| `investigator/` | Hermes, plus installing and running everything |
| `incidents/` | Hermes work queue |
| `tool_boundary/` | Controls what Hermes can read |
| `pipeline/` | Code for the sample pipeline in `infra/pipelines/s3-sqs-lambda` |

The first four never depend on the Hermes code.

### Adding to it

- **New log source:** add a connector in `collector/connectors/` and list it in
  `collector/registered.py`.
- **New check:** add it under `monitor/pipeline_health/` and give it a setting under
  `expect` in `monitor/pipeline_health/definition.py`.
- **New Hermes tool:** add a service in `tool_boundary/services/`, list it in
  `tool_boundary/registered.py`, and add its plugin in `investigator/tools/`.
