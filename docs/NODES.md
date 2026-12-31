# Nodes

A node looks at one place and turns what it finds into records. The
[tracking engine](ENGINE.md) only sees the records, so a node can work any way
it likes.

| Node | What it does |
| --- | --- |
| `cloudwatch_logs` | Reads an AWS log group |
| `s3_files` | Finds files in an S3 folder, and can look inside |
| `schedule` | Says when something is due |
| `sql` | Runs a query on Snowflake or SQLite |
| `python` | Runs your own Python file |

## Connections

A connection is access that a person approves, in `access.yaml`. A definition can only
name one. It can't change it, see its secrets, or reach anything that isn't listed. This
matters when an AI writes the definitions.

```yaml
version: 1
connections:
  my_aws:
    kind: aws
    account_id: "111111111111"
    region: us-east-1
    authentication: {source: instance}
    log_groups: [/app/uploads, /app/worker]
    folders: [my-bucket/output/]
  warehouse:
    kind: snowflake
    account: myorg-myaccount
    token_file: /config/snowflake-token
    role: MONITOR
    warehouse: MONITOR_WH
    database: ANALYTICS
  scripts:
    kind: code
    folder: /config/code
```

Use a Snowflake role that can only read. Its user needs a programmatic access
token and, by default, a network policy.

On your computer, any of these work. `make deploy` only sets up the AWS connection for
now.

## Sources

```yaml
sources:
  uploads:
    node: cloudwatch_logs
    connection: my_aws
    log_group: /app/uploads
    open_json: [details.event]   # a field that holds JSON as text
  orders:
    node: sql
    connection: warehouse
    time: updated_at
    id: [order_id, status]
    query: |
      SELECT order_id, status, updated_at FROM shop.orders
      WHERE updated_at >= :start AND updated_at < :end
  partner:
    node: python
    connection: scripts
    file: partner_orders
    options: {region: east}
```

Every node also has these settings:

| Setting | Meaning |
| --- | --- |
| `every` | How often to look |
| `delay` | How late a record can still appear |
| `lookback` | How far back to start the first time |
| `step` | The longest time to read at once when catching up |
| `open_json` | Fields that hold JSON as text |

### S3 files

```yaml
sources:
  orders:
    node: s3_files
    connection: my_aws
    bucket: my-bucket
    file: "output/{day}/{order_id}.json"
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
- Every look lists the whole folder. Use it for thousands of files, not millions.
- Opening a file takes about a second.
- S3 only shows the last copy of a file. If one was replaced before the monitor
  looked, the earlier copy is not seen.

### Schedule

```yaml
sources:
  due_daily:
    node: schedule
    at: "09:00"
    timezone: Europe/London
    days: [monday, tuesday, wednesday, thursday, friday]
    format: orders-%Y-%m-%d
```

Each due time becomes a record with `name`, `date`, and `time`. Use `name` as the ID of
what should arrive. For something more frequent, use `repeat: 15m` in place of `at`. Add
`hash: 24` if your files are named by the first 24 characters of a SHA-256 hash.

### Queries

A query can cost money, so `sql` looks every five minutes unless you change it.

## Your own code

Put a file in the `code` folder. It needs one function:

```python
def read(start_ms, end_ms, options):
    for order in fetch_orders(options["region"], start_ms, end_ms):
        yield {"time": order.created, "order_id": order.id}
```

It runs in its own process, with a time and memory limit and without the
monitor's environment. This stops mistakes, not bad intent. The code can use the
network and read files that the monitor can read, so only add code you trust.

## Writing a definition with AI

Every step is one command with a JSON answer, so an AI can do all of it. Run them in
the monitor's container, as `docker compose exec -T monitor
/opt/monitor/bin/python -m monitor COMMAND`, or on the server with
`make server ARGS="COMMAND"`.

| Command | What it does |
| --- | --- |
| `nodes` | Lists the nodes, their settings, and the connections |
| `sample` | Reads a few real records from the source you send it |
| `draft NAME` | Saves the YAML you send it, and says what is wrong and where |
| `try NAME` | Runs a draft over past time and returns what it would say |
| `publish NAME` | Makes the draft live |
| `discard NAME` | Throws a draft away |
| `definitions`, `show NAME` | Lists what is saved, or shows one |
| `stop NAME` | Stops following one |
| `events`, `status` | Shows what was found, and if all sources can be read |

None of them can change `access.yaml`. In the code, `nodes/workbench.py` and
`monitor/definitions.py` do this work.

## When a read fails

Nothing is lost and nothing is called missing. The node starts again from the
same place next time. If there was too much to read, it tries a shorter time.

## Adding a kind of node

Write a class like those in `nodes/`, describe its settings, and add it to
`nodes/registry.py`. The engine does not change.
