# Nodes

A node is a place in your pipeline that says what happened there. It turns what it finds
into records, and the [tracking engine](ENGINE.md) only sees the records.

There is only one kind of node, and it is only configuration:

| Part | What it answers | Examples |
| --- | --- | --- |
| Connector | Where, and with what access? | AWS, Snowflake |
| Reader | How do we ask? | SQL, a command, Python |
| Node | What does this say in my pipeline? | "Messages sent", "rows loaded" |

```yaml
nodes:
  rows_loaded:
    connector: warehouse       # where
    sql: |                     # how
      SELECT order_id, status, updated_at FROM shop.orders
      WHERE updated_at >= :start AND updated_at < :end
    time: updated_at           # which field says when
    id: [order_id, status]     # which fields tell records apart
```

## Connectors

A connector is one place and what may be read there. It is the only thing that gives
access, and only you can add or change one. A definition can just name it, so an AI that
writes definitions can't reach anything else.

Write each connector in a file of its own:

```yaml
# my_aws.yaml
kind: aws
account_id: "111111111111"
region: us-east-1
authentication: {source: file, path: /config/aws.json}
log_groups: [/app/uploads, /app/worker]
folders: [my-bucket/output/]
commands: [cloudwatch get-metric-statistics, sqs get-queue-attributes]
```

```yaml
# warehouse.yaml
kind: snowflake
account: myorg-myaccount
token_file: /config/snowflake-token
role: MONITOR
warehouse: MONITOR_WH
database: ANALYTICS
```

```yaml
# partner.yaml
kind: websites
websites: [partner.example.com]
```

Then save it. The monitor uses it within a minute:

```bash
make connect NAME=my_aws FILE=my_aws.yaml
```

- A definition can use many connectors, and many definitions can use the same one.
- To give two pipelines different access to one AWS account, make two connectors. Each can
  have its own role.
- `make connectors` lists them, and which live definitions use each one.
- Use a Snowflake role that can only read. Its user needs a programmatic access token and,
  by default, a network policy.

`make deploy` sets up one AWS connector on the server, called `aws`. Add others with
`make server-connect`. AWS must allow them too.

## Readers

A node uses one of these, by its name:

| Reader | What it does | Connector |
| --- | --- | --- |
| `cloudwatch_logs` | Reads an AWS log group | AWS |
| `s3_files` | Finds files in an S3 folder, and can look inside | AWS |
| `command` | Runs an AWS CLI command | AWS |
| `sql` | Runs a query | Snowflake, SQLite |
| `python` | Runs Python from the definition, in a closed box | Any, several, or none |
| `schedule` | Says when something is due | None |

### Logs

```yaml
nodes:
  uploads:
    connector: my_aws
    cloudwatch_logs: /app/uploads
    open_json: [details.event]   # a field that holds JSON as text
```

### S3 files

```yaml
nodes:
  orders:
    connector: my_aws
    s3_files: "my-bucket/output/{day:%Y-%m-%d}/{order_id}.json"
    open: json
    columns:
      order_id: text
      amount: number
      email: {type: text, allow_bad: 1%}
      coupon: {type: text, optional: true}
```

Each file becomes a record with `key`, `size`, and the parts of its name, here `day` and
`order_id`. With `open`, it also has `rows` and `problem`. `problem` says which columns
are wrong, and is empty when all is well. It never includes your data.

- `open` is `json` (a list of records), `json_lines`, or `csv`, up to 20 MB.
- A column holds `text`, `number`, `whole_number`, `boolean`, `date`, `timestamp`, or
  `any`.
- A file that is too large or archived has no `rows` or `problem`, so its rules give a
  warning.
- The first part of the name can be a date in UTC, made of `%Y`, `%m`, `%d`, and `%H`.
  Then only recent dates are listed, however many files there are. `written_within`
  says how long after the start of that date a file can still arrive. It is `48h` unless
  you change it, and later files are not seen.
- Without a date, every look lists the whole folder. Use that for thousands of files,
  not millions.
- S3 only shows the last copy of a file. If one was replaced before the monitor
  looked, the earlier copy is not seen.

### Schedule

```yaml
nodes:
  due_daily:
    schedule: "09:00"
    timezone: Europe/London
    days: [monday, tuesday, wednesday, thursday, friday]
    format: orders-%Y-%m-%d
```

Each due time becomes a record with `name`, `date`, and `time`. Use `name` as the ID of
what should arrive. For something more frequent, use `schedule: 15m`. Add
`hash: 24` if your files are named by the first 24 characters of a SHA-256 hash.

### SQL

`:start` and `:end` are the time to read. A query can cost money, so `sql` looks every
five minutes unless you change it.

### Commands

```yaml
nodes:
  messages_sent:
    connector: my_aws
    command: >-
      cloudwatch get-metric-statistics --namespace AWS/SQS
      --metric-name NumberOfMessagesSent --dimensions Name=QueueName,Value=orders
      --start-time :start --end-time :end --period 3600 --statistics Sum
    records: Datapoints        # the list in the answer
    time: end
    window: 1h
```

- Only commands listed in `commands` run, and only ones that read. There is no shell.
- Write several values as `--statistics Sum Average`. Write several `Name=,Value=` groups
  as one JSON list in quotes.
- The answer must fit one page. If it doesn't, the read fails and nothing is guessed.
- Use `:start_ms` and `:end_ms` for a command that wants milliseconds.

### Python

For anything the other readers can't do, write Python in the definition. It needs one
function, `read`:

```yaml
nodes:
  partner_orders:
    connector: partner
    python: |
      import json

      def read(job):
          page = job.web("https://partner.example.com/orders.json")
          for order in json.loads(page):
              if order["region"] == job.options["region"]:
                  yield {"time": order["created"], "order_id": order["id"]}
    options: {region: east}
```

| In the code | What it is |
| --- | --- |
| `job.start_ms`, `job.end_ms` | The time to read. The end is not included |
| `job.options` | The node's `options` |
| `job.web(url)` | The text of a page, from a `websites` connector |
| `job.sql(query, values)` | Rows, from a database connector |
| `job.command(text)` | The answer of an approved command, from an AWS connector |

The code can only reach the connectors that its node names. To use more than one, write a
list, such as `connector: [warehouse, partner]`, with at most one of each sort.

Python is off until you turn it on with `python: true` in
[`settings.yaml`](SETUP.md#settings).

The code runs in a closed box, so it can come from an AI. It can't open files, use the
network, start programs, or see a sign-in. It can only ask the monitor for the things
above, and the monitor checks each one. The box is tested every time before the code
starts. If it isn't closed, nothing runs.

- Common standard modules work, such as `json`, `csv`, `re`, and `datetime`. Others
  can't be imported.
- It gets 512 MB of memory, the time of one read, and 200 questions.
- If a question fails, the whole read fails, even if the code hides it.

## Settings that every node has

| Setting | Meaning |
| --- | --- |
| `every` | How often to look |
| `delay` | How late a record can still appear |
| `lookback` | How far back to start the first time |
| `step` | The longest time to read at once when catching up |
| `window` | Read whole windows, such as `6h`, each one once. For totals |
| `open_json` | Fields that hold JSON as text |

`sql`, `command`, and `python` also have `time` and `id`. Use `time: end` for an answer
that has no time of its own, such as a total or how full a queue is right now. An answer
about right now can't be tried on the past.

With `window`, every record gets a field `window`, which is when it started. See
[compare totals](ENGINE.md#compare-totals).

## Try a node

See a few real records before you write any rules. On your computer:

```bash
echo '{connector: my_aws, cloudwatch_logs: /app/uploads}' | \
  docker compose exec -T monitor /opt/monitor/bin/python -m monitor sample --last 1h
```

On the server, use `make server ARGS="sample --last 1h"` the same way. An AI can do this
[through MCP](OPERATIONS.md#let-an-ai-do-it).

## When a read fails

Nothing is lost and nothing is called missing. The node starts again from the
same place next time. If there was too much to read, it tries a shorter time.

## Adding your own

- **A new system**, such as Postgres: add a class in `connectors/` and list it in
  `connectors/registry.py`. If it answers SQL, the `sql` reader works on it right away.
- **A new way of asking**, such as HTTP: add a class in `readers/` and list it in
  `readers/registry.py`.

The engine and the nodes do not change.
