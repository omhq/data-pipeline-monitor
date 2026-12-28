# Configuration

Three YAML files tell Pipeline Monitor what to watch. They live in
`/srv/hermes-lab/` on the runtime host.

| File | Question it answers |
| --- | --- |
| `observations.yaml` | Where are the logs? |
| `log-rules.yaml` | Which log lines mean trouble? |
| `pipeline-health.yaml` | What data should arrive, and when? |

After any change, run `sudo labctl restart`. Your files are checked first. If
there is a mistake, the old settings keep running.

## Log sources

Give each log a name in `observations.yaml`:

```yaml
version: 2
sources:
  processor_logs:
    connector: cloudwatch_logs
    region: us-east-1
    location: /aws/lambda/hermes-lab-loader
```

Use `cloudwatch_logs` for a log group, or `cloudtrail` for changes to one AWS
resource. Each one must also be [approved](ACCESS.md#approve-what-it-can-read).

## Log rules

List the log lines you care about in `log-rules.yaml`:

```yaml
version: 1
consumer:
  id: log_rules
  enabled: true
  subscriptions:
    processor_logs:
      poll_interval: 2m
      initial_lookback: 24h
      overlap: 5m
rules:
  database_connection_failure:
    source: processor_logs
    severity: error
    match:
      any:
        - contains: 'connection refused'
        - contains: 'pool exhausted'
        - regex: '(?i)connection[^\n]*timed out'
```

- `severity: warning` creates a warning event. `error` and `critical` create bad
  events.
- `any` needs one match. `all` needs every match in the same log message.
- `contains` is case-sensitive. `regex` uses Python patterns.

To test a rule without waiting, see [try a log rule](OPERATIONS.md#try-a-log-rule).

`subscriptions` says how to read each log:

| Setting | Meaning | Allowed |
| --- | --- | --- |
| `poll_interval` | How often to check | `15s` to `1h` |
| `initial_lookback` | How far back to start | `1s` to `24h` |
| `overlap` | How far to re-read for late log lines | `0s` to `1h` |

## Expected deliveries

Describe the data you expect in `pipeline-health.yaml`. This example expects one
file a day:

```yaml
version: 4
consumer:
  id: pipeline_health
  enabled: true
  subscriptions: {}
sources:
  orders_output:
    adapter: s3_object
    resource: pipeline_output
    key_template: "orders/{delivery_id}.json"
pipelines:
  daily_orders:
    schedule:
      kind: daily
      at: "09:00"
      timezone: UTC
    identity:
      kind: date
    grace_period: 10m
    expectations:
      - id: output_arrived
        check: object_exists
        source: orders_output
```

In plain words: every day at 09:00 UTC, expect `output/orders/2026-10-30.json`,
with that day's date. Allow 10 extra minutes.

- `resource` is an approved S3 folder. `pipeline_output` normally means `output/`
  and `pipeline_input` means `input/`.
- `schedule` is daily, or an interval from one minute to one day.
- `identity` is how each file is named: by `date`, `timestamp`, or `sha256` hash.
- `grace_period` is how long to wait before calling it late, up to six hours.

### What you get

| What happened | Event |
| --- | --- |
| The file is there | good |
| The file arrived after a bad event | good, marked as late |
| The file could not be checked | warning |
| The file is missing after the deadline | bad |

A good event means the file exists. It does not mean the contents are correct.
Row counts, freshness, and schema checks are not available yet.

Checks cover the last 24 hours. Missing files are checked again about once a
minute until they arrive.

### Every-minute example

The sample pipeline names each file with a hash of its scheduled time:

```yaml
version: 4
consumer:
  id: pipeline_health
  enabled: true
  subscriptions: {}
sources:
  lab_output:
    adapter: s3_object
    resource: pipeline_output
    key_template: "{delivery_id}.json"
  lab_input:
    adapter: s3_object
    resource: pipeline_input
    key_template: "{delivery_id}.json"
pipelines:
  synthetic_loader:
    schedule:
      kind: interval
      every: 1m
      anchor: "2026-10-30T09:00:43Z"
    identity:
      kind: sha256
      timestamp_format: utc_seconds
      length: 24
    grace_period: 5m
    investigation_sources: [lab_input]
    expectations:
      - id: output_arrived
        check: object_exists
        source: lab_output
```

`anchor` must be a real run time from your pipeline, including the seconds. See
[set up the sample pipeline](OPERATIONS.md#set-up-the-sample-pipeline).

### Expected log events

You can also expect a log line instead of a file. This works for JSON logs:

```yaml
version: 4
consumer:
  id: pipeline_health
  enabled: true
  subscriptions:
    processor_logs:
      poll_interval: 1m
      initial_lookback: 24h
      overlap: 5m
sources:
  loader_started:
    adapter: collected_events
    resource: processor_logs
    correlation_field: run_id
    event_field: event
    event_value: input_read_started
    settle_delay: 1m
pipelines:
  synthetic_loader:
    schedule:
      kind: interval
      every: 1m
      anchor: "2026-10-30T09:00:43Z"
    identity:
      kind: sha256
      timestamp_format: utc_seconds
      length: 24
    grace_period: 5m
    expectations:
      - id: loader_started
        check: event_observed
        source: loader_started
```

This looks for a log line where `run_id` matches the delivery and `event` is
`input_read_started`. `settle_delay` allows for slow logs and can't be longer than
`overlap`. If some logs could not be read, you get a warning, not a bad event.

## Notes for Hermes

If you use Hermes, you can add advice to a pipeline, or at the top level of
`log-rules.yaml`:

```yaml
investigation:
  objective: Explain why the orders file is missing.
  instructions: Check the partner export log first. It runs at 08:30.
```

Both lines are optional. Monitoring ignores them.
