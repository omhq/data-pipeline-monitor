# Architecture

The monitoring engine collects pipeline evidence, compares it with your YAML,
and writes good, warning, and bad events to an event pool. Hermes is an optional
reader of that pool. The engine never calls Hermes, waits for it, or imports its
code.

## Runtime hosts

The runtime runs on EC2 or in a local Amazon Linux container. Both use Python
3.14, the same release installer, and systemd services and timers. With Hermes
enabled, they also run a pinned Hermes image and an isolated tools container.
The local host has its own nested Docker daemon. Rebuilding activates a source
release through the same installation path; configuration and databases live in
persistent Docker volumes.

| Target | Runs | When |
| --- | --- | --- |
| `hermes-lab.target` | Collection, log rules, delivery checks | Always |
| `hermes-lab-agent.target` | Executor, Hermes containers, investigations, report delivery | `hermes_enabled` is true |

The local Compose host runs in the foreground and forwards its service journal
to the terminal. Ctrl+C shuts down systemd services and the nested Docker
daemon within the host's 90-second stop grace period.

Local Make commands require no local Python environment. A disposable setup
container validates resource configuration and the credential export supplied
by your local AWS CLI. Separate disposable containers run tests, lint, formatting,
and compilation with Python 3.14. Checks have no network or runtime state;
formatting mounts the checkout to apply changes. An editor `.venv` is optional.

Local execution uses the approved AWS resources and the same investigation
limits. A shared trusted provider supports explicit profiles, instance
credentials, and private credential files with optional role assumption. Local
setup uses your selected profile directly unless you configure a role; EC2
selects its instance role and scoped investigator role. AWS Backup and the EC2
health metric remain specific to EC2; local health checks inspect the same
application services and databases.

## Overview

```mermaid
flowchart TB
    subgraph pipeline["AWS · Example data pipeline"]
        direction LR
        producer["Scheduled<br/>Producer Lambda"] --> input[("S3<br/>input/")]
        input --> queue["SQS"]
        queue --> processor["Processor Lambda"]
        processor --> output[("S3<br/>output/")]
    end

    subgraph engine["Runtime host · Monitoring engine"]
        direction LR
        collector["Collector"] --> evidence[("Collected evidence")]
        evidence --> rules["Log rules"]
        evidence --> checks["Delivery checks"]
        rules --> pool[("Event pool<br/>good, warning, bad")]
        checks --> pool
    end

    subgraph agent["Runtime host · Optional Hermes"]
        direction LR
        intake["Event intake"] --> queue2[("Incident queue")]
        queue2 --> hermes["Hermes Agent<br/>Scoped evidence reads"]
        hermes -->|Host validates findings| reports["Reports<br/>Markdown + JSONL"]
    end

    pipeline -.->|Existing logs| logs["CloudWatch Logs"]
    logs -->|Poll configured sources| collector
    output -.->|List expected keys| checks
    pool -->|Warning and bad events| intake
    pool --> cli["labctl events"]
    reports -->|Agent prose + metadata| email["Email via SNS<br/>When configured"]

    classDef pipeline fill:#eff6ff,stroke:#2563eb,color:#1e3a8a
    classDef observe fill:#f1f5f9,stroke:#64748b,color:#0f172a
    classDef agent fill:#ecfdf5,stroke:#059669,color:#064e3b
    classDef report fill:#f5f3ff,stroke:#7c3aed,color:#4c1d95
    class producer,input,queue,processor,output pipeline
    class logs,collector,evidence,rules,checks,pool,cli observe
    class intake,queue2,hermes agent
    class reports,email report
    style pipeline fill:transparent,stroke:#94a3b8
    style engine fill:transparent,stroke:#94a3b8
    style agent fill:transparent,stroke:#94a3b8
```

## Data flow

The lab producer writes five JSON records each minute, sometimes with bad data.
Schedule-derived run IDs and conditional writes prevent duplicate delivery from
replacing input. S3 notifications pass through SQS to the processor, which
validates input and doubles numeric `amount` values. Files stay in S3:

```text
input/<run-id>.json
output/<run-id>.json
runs/<run-id>/<attempt-id>.json
```

Retries reuse the output key and create new attempt records; exhausted SQS
messages go to the DLQ. JSON logs carry run, attempt, and SQS identifiers and a
final per-file status. Input contents and queue bodies are never logged.

## Monitoring engine

Detectors declare subscriptions to a shared source catalog. The compiler merges
requests for the same source into one polling plan. Separate timers run
collection, log rules, and delivery checks, so one failing job does not stop
the others. Each job writes its status beside the databases in
`/var/lib/hermes-lab-observations/`.

### Event pool

`events.sqlite3` holds one record for each thing the engine noticed:

| Field | Meaning |
| --- | --- |
| `level` | `good`, `warning`, or `bad` |
| `kind` | `log_match` or `delivery_check` |
| `subject` | Source name or pipeline ID |
| `summary` | One line for people |
| `details` | Matched rules and record, or the full check result |
| `investigation` | Optional context copied from your YAML |

| Result | Level |
| --- | --- |
| Expected delivery evidence is present, including late arrivals | `good` |
| Evidence could not be confirmed | `warning` |
| Delivery evidence is missing after its deadline | `bad` |
| Log rule matched with severity `warning` | `warning` |
| Log rule matched with severity `error` or `critical` | `bad` |

An event's identity comes from what was observed, so repeated work never adds
it twice. A delivery reports each status once. Detectors commit events before
their own progress. The pool keeps seven days and at most 300,000 events; when
full, it refuses new events and the detector reports a failure instead of
dropping older ones. The absence of an event is not proof of health: check
that the engine is running and its sources are covered.

Readers keep their own position and open the pool read-only.
`monitor/pool.py::read_after` returns events in order. `pool_id` changes when
the pool is reset or restored, which tells a reader to start over.

### Package boundaries

| Package | Owns |
| --- | --- |
| `observations/` | Shared contracts, evidence, coverage, detector positions, bounded queries |
| `aws_access/` | Explicit credential sources, optional role assumption, account and principal validation |
| `collector/` | Source catalog, polling plan, connectors, ingestion and collection audit |
| `monitor/` | Event pool, log rules, delivery checks, YAML templates, configuration compiler |
| `incidents/` | Optional queue, instruction snapshots, claims, findings and attempt accounting |
| `tool_boundary/` | Optional tool authorization, budgets, execution, audit and evidence receipts |
| `investigator/` | Optional event intake, agent, tools and skills; also host installation and recovery in `runtime/` |

`monitor`, `collector`, `observations`, and `aws_access` import no incident,
tool, or investigator code, and a test runs the engine with only those packages
present. The observation core and executor use the standard library;
configuration parsing uses pinned PyYAML. Capability plugins and skills live
with their capability; ordinary plugins live under `investigator/tools/`. Host
policy and evidence stay outside the model container. See
[access boundaries](ACCESS.md).

### Collection and observations

The collector saves successful and informational events as well as failures.
It runs independently of detectors and Hermes, resumes
unfinished collection after a restart, and records completed ranges and errors.

The observation database stores each event with its source, event identity,
event time, and collection time. Repeated reads keep one copy. Detectors keep
independent positions and can read the same evidence at different speeds.
Retention gaps, partial collection, and failed reads remain explicit; missing
evidence cannot establish absence. See [collection, progress, and coverage](OBSERVATION_CONFIG.md#collection-progress-and-coverage).

### Log rules

Log rules apply your configured patterns to saved CloudWatch events and emit an
event for each matching record. Changed rules replay retained evidence; a match
that the pool already holds for an unchanged rule is not added again. Failed
evaluation leaves unread work in place and records an error.
See [log-rule configuration](OBSERVATION_CONFIG.md#log-rules).

### Delivery checks

Schedules, delivery identities, evidence adapters, and checks are independent.
S3 checks inspect exact approved keys; collected-event checks query saved
evidence and coverage. A missing object or log event is reported after the
delivery's deadline without needing an error log. These checks do not establish
correct contents or a complete load. Missing evidence remains unknown when
collection has gaps or has not allowed enough time for delayed logs.

The engine reads S3 with the host's approved AWS principal. Check history lives
in `/var/lib/hermes-lab-observations/checks.sqlite3`. See
[expectation configuration](OBSERVATION_CONFIG.md#pipeline-delivery-expectations).

### Extending the engine

Connectors implement `collector/connectors/base.py::Connector` and register in
`collector/registered.py`. Each class owns its source fields, authorization,
requests, and response validation:

| Method | Responsibility |
| --- | --- |
| `validate_definition` | Validate and normalize catalog fields |
| `prepare_template` | Bind an initial template to trusted host settings |
| `resolve` | Produce an authorized source with a stable identity |
| `authorize` | Recheck the source against current policy |
| `read` / `_read` | Apply shared bounds and return a validated provider page |

Source identity includes provider scope and every selector affecting evidence;
aliases and consumer schedules do not change it. Preserve native event identity
and original payloads. Malformed or out-of-scope responses must fail rather than
appear as empty successful reads. Add reviewed host/IAM permissions as needed;
YAML can select registered connectors but cannot grant access or load code.

A detector owns its manifest, configuration class, service, and progress.
`observations/delivery.py` provides bounded batches of evidence and
`monitor/pool.py::emit` adds events. Detector failures leave its position
unchanged without becoming collection errors.

Pipeline-health checks select compatible registered evidence adapters. Existing
JSON events use `collected_events`; add an adapter for a different query or
observation shape. SQS/Lambda metadata tools do not provide message-level detection.

### Configuration packages

`monitor/configurations.py` registers each package's
YAML filename, compiled filename, trusted provider, and optional template path.
Configuration, snapshot, restore, reset, and status all use this inventory.
Provider imports are deferred, so backup needs no YAML dependency.

Package-owned classes implement `observations/configurations/base.py::Configuration`:

| Method | Responsibility |
| --- | --- |
| `load` | Read and validate the definition |
| `sources` / `consumers` | Contribute authorized sources or subscription manifests |
| `validate_graph` | Check requirements against the combined plan and host policy |
| `compile` | Produce the package's JSON configuration |

The source catalog produces `collection.json`; consumers produce their own
compiled definitions under `/etc/hermes-lab`. The compiler validates the whole
graph and prepares outputs before writing. Existing operator YAML and comments
stay intact unless explicitly replaced. File replacements are atomic individually;
consumers reject mismatched compiled revisions until you recompile.

Add a class and one registration to include its files in this lifecycle. Service
activation and permissions remain explicit deployment work. `--consumer` adds
planning requirements only; it does not install or start a package.

## Optional Hermes investigations

Hermes is off unless you set `hermes_enabled`. See [enabling Hermes](SETUP.md#enable-hermes).
The investigation worker reads new warning and bad events from the pool, groups
them into incidents, and saves its position in the same transaction. Its first
read starts 24 hours back. Events from the same recognized lab run share one
incident, as do repeated results for one delivery. Repeats can raise an
incident's severity but do not reopen completed findings.

One worker claims one incident at a time. Chat and maintenance share its model
lock; monitoring continues independently. If the pool cannot be read, saved
incidents still run and host health reports `event_intake_failed`.

### Claims and durability

The incident database stores queued incidents, their investigation
instructions, findings, and attempts in SQLite. Pending investigations and
attempt counts survive restarts; the central investigator reads this queue.

Claims atomically save an ownership token, ten-minute lease, and attempt charge.
Only the current unexpired claim can save findings. Interrupted attempts remain
charged; a new session revalidates current authorization after lease expiry.

SQLite is authoritative; Markdown and JSONL reports are derived views that can
be exported after a crash without another model call. A collector reset archives
evidence, events, findings, and queue while retaining spent attempts. Use persistent storage and
[recovery procedures](RECOVERY.md) for checkpoints and backups.

### Detection scope

Default log rules detect explicit processor file failures. Run incidents get
scoped object/log tools; plain-text matches get logs within ±5 minutes. Other
symptoms need configured rules or expectations. Delivery retries and investigation
attempts are separate. There is no automatic remediation.

### Investigating deliveries

`investigator/capabilities/pipeline_health/` gives Hermes the same expectations
and evaluation code as the engine. Its checks run through the trusted executor
and never change monitoring history or emit events. The executor can read the
engine's databases but cannot write them.

Each incident saves its delivery, definition revision, and any investigation
context from your YAML. Its scope is limited to configured evidence for that
delivery and nearby approved logs. Receipts preserve original observation times.
Trusted instructions and the report format live with Hermes, in
`investigator/runbooks/INCIDENT.md` and the capability's skill.

## Interactive chat

Chat uses the same worker, plugins, and executor with a resource scope. Follow-ups
share the remaining budget. Exit, expiry, revocation, disconnect, or executor
restart ends access; saved history cannot restore it.

Automatic investigations wait during chat without spending attempts. Chat history
lives under `/srv/hermes-lab/hermes/`; answers are not automatically saved as
findings. Automatic citations are host-validated; chat citation use also relies
on runtime instructions.

## Investigation limits

The first rows apply to the engine; the rest apply only to Hermes. Chat and
automation share `investigator/runtime/config.yaml`, installed as
`/srv/hermes-lab/hermes/config.yaml`. It selects the model, run budget, retries,
and plugins. Host [access limits](ACCESS.md#current-limits) apply independently.

| Setting | Current value |
| --- | --- |
| Collector tick / default source interval | 15 seconds / two minutes |
| Delivery-check tick / recheck | 15 seconds after completion / at least one minute |
| Automatic delivery coverage | Deadlines in the preceding 24 hours; eight checks/tick, 25-second deadline |
| Initial lookback / default overlap | 24 hours / five minutes; set in YAML |
| Collection per invocation | Five pages/feed; 100 CloudWatch or 50 CloudTrail events/page; 60-second shared deadline |
| Catch-up windows | Up to two hours each; initial lookback does not cap backlog |
| Regex compile/evaluation | Three seconds/request; 256 MiB worker limit on Linux |
| Automatic attempts | Three per rolling hour; three per incident |
| Investigation tick / retry backoff | 15 seconds after completion / ten minutes |
| Model budget | Ten iterations; 180 seconds |
| Worker timeout / claim lease | 240 seconds plus kill grace / 600 seconds |

Failures and interruptions count. `--retry-incident` skips pending backoff only;
chat and explicit verification are outside the automatic hourly limit.

## Health and storage

Host diagnostics go to stderr with UTC time, level, and module; command JSON goes
to stdout. Pipeline logs retain JSON matching fields. Audits remain separate.

A one-minute health timer checks disk, engine timers, status files, collection
progress, and a backup within 36 hours. With Hermes enabled it also checks the
agent's services, event intake, and exhausted incidents. Backup checks cache for
one hour. Pause retains disk/backup checks. CloudWatch notification actions are
separately disabled by default.

Hermes reports live in `/srv/hermes-lab/findings/reports/`. Optional SNS email sends
validated prose and incident metadata; evidence stays on the host. Delivery
state survives restarts and collector resets. Reports get three attempts, at
least five minutes apart, with one attempt/minute globally. Topic changes never
redirect pending messages. SNS acceptance does not prove inbox delivery, and a
crash before saving acceptance can cause duplicates.

The default host is `t3.medium` with 30 GiB encrypted gp3 storage and daily
backups. Stopping saves compute charges; storage and other services remain
billable. T3 Standard can throttle sustained CPU use.
