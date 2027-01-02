# Describe a pipeline

A definition is a YAML file that says what a healthy pipeline looks like. The tracking
engine uses it to follow things through a pipeline: files, orders, reports,
or anything else with an ID. It tells you when one is late, missing, or wrong.

[Nodes](NODES.md) bring it records. To save, try, and publish a definition, see
[daily use](OPERATIONS.md#change-what-is-monitored).

## The idea

| Word | Meaning | Example |
| --- | --- | --- |
| Node | A place that says what happened | A log group, a database table |
| Thing | Anything with an ID | A file, an order, a report |
| Event | Something that happened to a thing | The file landed |
| Link | A record that names two things | This file came out of that ZIP |
| Rule | What should be true | Loaded within 20 minutes |

You describe these in YAML. The engine doesn't know what a file or an order is,
so a new kind of pipeline needs new YAML and no new code.

## Example

```yaml
version: 1
nodes:
  uploads:
    connector: my_aws                # see NODES.md
    cloudwatch_logs: /app/uploads
  worker:
    connector: my_aws
    cloudwatch_logs: /app/worker

pipelines:
  file_loader:
    things:
      file: {label: path}

    events:
      landed:
        node: uploads
        thing: {file: version}      # the field that holds the ID
        keep: {path: key}           # values to remember
      loaded:
        node: worker
        when: {stage: COMPLETED}
        thing: {file: version_id}   # the same ID under another name
        keep: {rows: rows_loaded}

    rules:
      reached_the_end:
        after: landed
        expect: loaded
        within: 20m
      has_rows:
        value: loaded.rows
        more_than: 0
        otherwise: warning
```

Values you `keep` also show up in the trace of each event and in emails. Keep what helps
you see why something broke, such as `keep: {reason: message}` for the error message of a
failed step. Don't keep private data. It is saved and can be emailed.

Three full examples are tested: the
[mock pipeline](../infra/pipelines/s3-sqs-lambda/pipelines.yaml),
[files and ZIPs](../tests/engine/pipelines/files.yaml), and
[orders and reports](../tests/engine/pipelines/orders.yaml).

## Rules

| Rule | What it checks |
| --- | --- |
| `after`, `expect`, `within` | One of these events happens in time |
| `every`, with `expect` | It happens to every linked thing |
| `never`, `cleared_by` | This event does not happen, or is fixed later |
| `value` | Compare a value, a `count` of linked things, or a `sum` over them |

Compare with `equals`, `not_equals`, `more_than`, `less_than`, `at_least`, or
`at_most`, using a number or another value.

A broken rule is `bad`. Add `otherwise: warning` to make it a warning. A value
that can't be read is always a warning.

## Splits and merges

A thing never changes its ID. Something made from it is a new thing with a link.

```yaml
links:
  came_out_of:
    reverse: unpacks_to
    node: worker
    when: {stage: CHILD_WRITTEN}
    from: {file: {path: key}}   # found by a value it kept, not by its ID
    to: {file: version_id}

rules:
  zip_contents_loaded:
    after: unpacked
    every: unpacks_to
    expect: loaded
    within: 30m
```

Follow a link backwards by its `reverse` name. Follow several with a list, such
as `every: [counts, ships_in]`.

## Compare totals

When you can't follow each message or row, compare how many there were. Here the thing
is a time window:

```yaml
version: 1
nodes:
  queue:
    connector: my_aws
    command: >-
      cloudwatch get-metric-statistics --namespace AWS/SQS
      --metric-name NumberOfMessagesSent --dimensions Name=QueueName,Value=orders
      --start-time :start --end-time :end --period 21600 --statistics Sum
    records: Datapoints
    time: end
    window: 6h
    delay: 10m
  warehouse:
    connector: warehouse
    sql: |
      SELECT count(*) AS total FROM shop.orders
      WHERE created_at >= :start AND created_at < :end
    time: end
    window: 6h
    delay: 1h          # how long loading may take

pipelines:
  order_totals:
    things:
      window: {}
    events:
      sent: {node: queue, thing: {window: window}, keep: {messages: Sum}}
      loaded: {node: warehouse, thing: {window: window}, keep: {rows: total}}
    rules:
      enough_sent: {value: sent.messages, at_least: 1000, otherwise: warning}
      all_loaded: {value: loaded.rows, equals: {value: sent.messages}}
```

Each total is read once, after its window has ended and its `delay` has passed. This shows
that the numbers differ, but not which message was lost. A queue can also count a message
twice when it was sent twice.

## Reuse

Put shared parts in `profiles`, then use `profile: NAME` in a pipeline. The
pipeline can replace any part, or remove it with `false`.

Use `groups` for things that need other limits:

```yaml
groups:
  small_files:
    match: {landed.path: {starts_with: incoming/small/}}
    rules:
      usual_size: {value: loaded.rows, at_most: 1000, otherwise: warning}
```

The first group that matches wins.

## What you can count on

- The same records and YAML give the same answers, in any order.
- Nothing is called missing until every node the rule needs has been read past
  the deadline.
- If a record arrives late and changes an answer, you are told.
- After you edit the YAML, only open and new things are checked again.

## Limits

- Two things are connected only if a record names both. If nothing says which
  orders are in a report, you can only compare totals.
- A deadline starts at the first `after` event for an ID. For something that
  repeats, put the date in the ID, such as `thing: {report: [name, day]}`.
- To notice that nothing came at all, something must say that it was due. Use a
  [schedule](NODES.md#schedule).
- When a link finds a thing by a kept value, that value must be unique.
