# Configuration

One file, `pipelines.yaml`, tells Pipeline Monitor what healthy looks like. It
lives in `/srv/hermes-lab/` on the runtime host.

After any change, run `sudo labctl restart`. Your file is checked first. If there
is a mistake, the old settings keep running.

## A full example

This pipeline should deliver one file a day, without database errors:

```yaml
version: 1

logs:
  processor_logs:
    connector: cloudwatch_logs
    region: us-east-1
    location: /aws/lambda/hermes-lab-loader

pipelines:
  daily_orders:
    schedule:
      kind: daily
      at: "09:00"
      timezone: UTC
    identity:
      kind: date
    grace_period: 10m

    expect:
      output_arrived:
        folder: pipeline_output
        file: "orders/{delivery_id}.json"

    problems:
      database_connection_failure:
        log: processor_logs
        severity: error
        match:
          any:
            - contains: 'connection refused'
            - contains: 'pool exhausted'
            - regex: '(?i)connection[^\n]*timed out'
```

In plain words: every day at 09:00 UTC, expect `output/orders/2026-10-30.json`,
with that day's date. Allow 10 extra minutes. Report any database error in the log.

| Part | Question it answers |
| --- | --- |
| `logs` | Where are the logs? |
| `schedule`, `identity`, `grace_period` | When should data arrive, and what is it called? |
| `expect` | What should be there? |
| `problems` | Which log lines mean trouble? |

A pipeline needs `expect`, `problems`, or both. With only `problems`, leave out the
schedule parts. You can describe up to eight pipelines. To pause one, add
`enabled: false` to it.

## Logs

Give each log a name, then use that name in your pipelines. A log is only read
when a pipeline uses it.

Use `cloudwatch_logs` for a log group, or `cloudtrail` for changes to one AWS
resource. Each one must also be [approved](ACCESS.md#approve-what-it-can-read).

You can also add these to a log:

| Setting | Meaning | Allowed | If left out |
| --- | --- | --- | --- |
| `poll_interval` | How often to check | `15s` to `1h` | `2m` |
| `initial_lookback` | How far back to start | `1s` to `24h` | `24h` |
| `overlap` | How far to re-read for late log lines | `0s` to `1h` | `5m` |

## Expected data

- `schedule` is daily, or an interval from one minute to one day.
- `identity` is how each delivery is named: by `date`, `timestamp`, or `sha256`
  hash. That name replaces `{delivery_id}`.
- `grace_period` is how long to wait before calling it late, up to six hours.
- `folder` is an approved S3 folder. `pipeline_output` normally means `output/` and
  `pipeline_input` means `input/`.

### What you get

| What happened | Event |
| --- | --- |
| The data is there | good |
| The data arrived after a bad event | good, marked as late |
| It could not be checked | warning |
| The data is missing after the deadline | bad |

A good event means the file exists. It does not mean the contents are correct.
Row counts, freshness, and schema checks are not available yet.

Checks cover the last 24 hours. Missing files are checked again about once a
minute until they arrive.

### Every-minute example

The sample pipeline names each file with a hash of its scheduled time:

```yaml
version: 1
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
    expect:
      output_arrived:
        folder: pipeline_output
        file: "{delivery_id}.json"
    related_files:
      input:
        folder: pipeline_input
        file: "{delivery_id}.json"
```

`anchor` must be a real run time from your pipeline, including the seconds. See
[set up the sample pipeline](OPERATIONS.md#set-up-the-sample-pipeline).

### Expect a log line

You can also expect a log line instead of a file. This works for JSON logs:

```yaml
version: 1
logs:
  processor_logs:
    connector: cloudwatch_logs
    region: us-east-1
    location: /aws/lambda/hermes-lab-loader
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
    expect:
      loader_started:
        log: processor_logs
        delivery_field: run_id
        field: event
        equals: input_read_started
```

This looks for a log line where `run_id` matches the delivery and `event` is
`input_read_started`. If some logs could not be read, you get a warning, not a bad
event.

Logs can be slow, so it waits one more minute before deciding. Change that with
`settle_delay`. It can't be longer than the log's `overlap`.

## Problems

- `severity: warning` creates a warning event. `error` and `critical` create bad
  events.
- `any` needs one match. `all` needs every match in the same log message.
- `contains` is case-sensitive. `regex` uses Python patterns.

If two pipelines share a log, each one gets its own events.

To test a problem without waiting, see
[try a log rule](OPERATIONS.md#try-a-log-rule).

## Notes for Hermes

If you use Hermes, you can add advice to a pipeline:

```yaml
investigation:
  objective: Explain why the orders file is missing.
  instructions: Check the partner export log first. It runs at 08:30.
```

Both lines are optional. You can also list `related_files`, as in the every-minute
example, for Hermes to read. Monitoring ignores all of these.
