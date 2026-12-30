# Nodes

A node looks at one place and turns what it finds into records. The
[tracking engine](ENGINE.md) only sees the records, so a node can work any way
it likes.

| Node | What it does |
| --- | --- |
| `cloudwatch_logs` | Reads an AWS log group |
| `sql` | Runs a query on Snowflake or SQLite |
| `python` | Runs your own Python file |

Nodes are new and the monitor does not use them yet.

## Connections

A connection is access that a person approves. A definition can only name one.
It can't change it, see its secrets, or reach anything that isn't listed. This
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

`nodes.workbench.Workbench` has what an AI needs. It returns plain data and
never changes a running monitor.

| Step | What it does |
| --- | --- |
| `describe` | Lists the nodes, their settings, and the connections |
| `sample` | Reads a few real records from a source |
| `check` | Says what is wrong with a definition, and where |
| `try_out` | Runs a definition over past time and returns what it would say |

## When a read fails

Nothing is lost and nothing is called missing. The node starts again from the
same place next time. If there was too much to read, it tries a shorter time.

## Adding a kind of node

Write a class like those in `nodes/`, describe its settings, and add it to
`nodes/registry.py`. The engine does not change.
