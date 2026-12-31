# Hermes checks

This is an older format. Only the optional [Hermes agent](SETUP.md#hermes) uses it, until
it moves to the new events. For the monitor itself, see
[describe a pipeline](ENGINE.md).

One file, `pipelines.yaml`, tells Hermes what healthy looks like. After any change, open
the Hermes container with `make hermes-shell` and run
`sudo labctl restart --pipelines /path/to/pipelines.yaml` there. Your file is checked
first.

## A full example

This pipeline should deliver one file a day, without database errors:

```yaml
version: 1

logs:
  processor_logs:
    connector: cloudwatch_logs
    region: us-east-1
    location: /aws/lambda/mock-s3-sqs-lambda-loader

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
| The data arrived, or was fixed, after a bad event | good, marked as recovered |
| It could not be checked | warning |
| The row count is allowed but unusual | warning |
| The data is missing after the deadline | bad |
| The contents break your rules | bad |

Unless you add the rules below, a good event only means the file exists.

The first check is for the latest delivery that was due when you added the pipeline.
After that, checks cover the last 24 hours. Missing files are checked again about once a
minute until they arrive. Files with a content problem are checked again about
every ten minutes, in case you replace them.

### Check what is inside

Add `rows`, `fields`, or both to a file:

```yaml
expect:
  output_arrived:
    folder: pipeline_output
    file: "orders/{delivery_id}.json"
    rows:
      at_least: 100
      usual:
        between: [900, 1100]
    fields:
      order_id: text
      ordered_at: timestamp
      amount:
        type: number
        allow_bad: 1%
      coupon:
        type: text
        optional: true
```

In plain words: fewer than 100 rows is bad. 100 or more is allowed, but anything
outside 900 to 1,100 gives a warning. Every row needs an order ID, a time, and an
amount, but up to 1% of the amounts can be wrong. The coupon can be left out.

**Rows.** Use whichever fits, or combine a lower and an upper limit:

| Setting | Example |
| --- | --- |
| `equals` | `equals: 24` |
| `more_than`, `less_than` | `more_than: 0` |
| `at_least`, `at_most` | `at_most: 5000` |
| `between` | `between: [900, 1100]`, including both ends |
| `usual` | Any of the above. Outside it is a warning, not bad |

If you only set `fields`, an empty file is still bad. To allow empty files, add
`rows: {at_least: 0}`.

**Fields.** Each field must be in every row, with a value of the right type:
`text`, `number`, `whole_number`, `boolean`, `date` (`2026-10-30`), `timestamp`
(`2026-10-30T09:00:00Z`), or `any`.

- `optional: true` means it can be missing or empty. If it is there, the type must
  still match.
- `allow_bad` is how many bad rows are fine: a number like `5`, or a share like `1%`.

**Files.** It reads `.json` (a list of records), `.jsonl` or `.ndjson` (one record
per line), and `.csv` (with a header row), up to 20 MB. For other file endings, add
`format: json`, `json_lines`, or `csv`. Compressed and Parquet files are not
supported yet.

Events show counts, field names, and the first bad row number. They never include
your data.

### Every-minute example

This is for a pipeline that names each file with a hash of its
scheduled time, like the [mock pipeline](SETUP.md#add-the-mock-pipeline):

```yaml
version: 1
pipelines:
  synthetic_loader:
    schedule:
      kind: interval
      every: 1m
      anchor: "2026-01-01T00:00:00Z"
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

`anchor` is any past run time. It sets the second each run is due. Runs before it are
ignored.

### Expect a log line

You can also expect a log line instead of a file. This works for JSON logs:

```yaml
version: 1
logs:
  processor_logs:
    connector: cloudwatch_logs
    region: us-east-1
    location: /aws/lambda/mock-s3-sqs-lambda-loader
pipelines:
  synthetic_loader:
    schedule:
      kind: interval
      every: 1m
      anchor: "2026-01-01T00:00:00Z"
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

## Notes for Hermes

If you use Hermes, you can add advice to a pipeline:

```yaml
investigation:
  objective: Explain why the orders file is missing.
  instructions: Check the partner export log first. It runs at 08:30.
```

Both lines are optional. You can also list `related_files`, as in the every-minute
example, for Hermes to read. Monitoring ignores all of these.
