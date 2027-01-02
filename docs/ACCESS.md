# Access and safety

Data Pipeline Monitor can't change your pipelines, and it only reads what you approve.
The only things it sends to AWS are its own alerts and a sign that it is running.

## Approve what it can read

Access is set in one place: the [connector](NODES.md#connectors). Each one is one system,
one sign-in or role, and a list of what may be read there. A pipeline can read what the
connectors in its definition allow, and nothing else.

| On your computer | On the server | What it does |
| --- | --- | --- |
| `make connectors` | `make server ARGS="connectors"` | Lists them, and which definitions use them |
| `make connect NAME=... FILE=...` | `make server-connect NAME=... FILE=...` | Adds or changes one |
| `make disconnect NAME=...` | `make server-disconnect NAME=...` | Deletes one that nothing live uses |

Changes work within a minute. If you take away something that a live definition needs, that
definition stops, and `make connect` tells you which.

Any definition can use any connector, whether you or an AI wrote it. So look at the
connector when you decide what may be read, not at each definition.

Connectors are saved in a database of their own. The running monitor and the AI tools can
only read it. Only the commands above can change it. It holds no passwords, only where to
find them.

On the server, the connector called `aws` uses the server's own role, and every
`make deploy` sets it again. Change it in `infra/monitor/terraform.tfvars`, review and
apply the plan, then [deploy](SETUP.md#install-or-update-the-monitor).

| EC2 setting | Allows |
| --- | --- |
| `evidence_bucket_name` | One S3 bucket, under `input/`, `output/`, and `runs/` |
| `evidence_log_group` | The main log group |
| `collection_log_groups` | More log groups |
| `collection_buckets` | More S3 buckets, under the same folders |

Two things allow more than one place:

- A command under `commands` can read whatever the sign-in can, not only the log groups
  and folders you listed. Use a read-only role.
- [Python](NODES.md#python) runs in a closed box, without files, network, or sign-ins, but
  it can use every connector its node names. The address of a page can carry information
  out, such as rows from a database. Only add websites you trust. Python is off unless you
  turn it on in `settings.yaml`.

The monitor saves the IDs and values that a definition asks it to `keep`, for about a
week. It never saves what is inside a file. Alerts and events show IDs, labels, and
compared values, so choose ones you are happy to see in an email.

## What an AI can do

An AI that you [connect](OPERATIONS.md#let-an-ai-do-it) can read what your
connectors allow, and change definitions. It can't change a connector, see a sign-in, or change your
pipelines.

`sample` shows it real log lines, file names, and query results, which then go to the
company that runs the AI. Only approve data you are happy to share with it. Records could
also hold text that tries to mislead an AI, so look at what it published.

It opens no port. Your AI app starts it through Docker on your computer, or through SSH on
the server, so only someone who already has that access can use it.

## Your AWS sign-in

- On your computer, it uses a copy of the AWS profile you choose, never your default
  one. The copy is in `.local/monitor/`, which only you can open. For tighter control,
  set `authentication.assume_role_arn` to a read-only role.
- On EC2, it uses the server's own role. That role can read what you approved, send
  alerts, and download the monitor's image. Nothing else.
- If the sign-in expires, reading stops until you renew it.

The container runs without admin rights and can't change its own files.

## What Hermes can do

These rules are for the optional [Hermes agent](SETUP.md#hermes), which has its own
settings in `.local/runtime.yaml`.

Hermes never sees your AWS sign-in. It asks a separate program on the host, which
checks each request, reads the data, and keeps a record.

Hermes can read approved logs, files under `input/`, `output/`, and `runs/`, and
delivery check results. It can't change, delete, or send anything on AWS.

| Limit | Investigation | Chat |
| --- | --- | --- |
| Time | 5 minutes | 30 minutes |
| Reads | 10 | 60 |
| Data | 1 MiB | 4 MiB |

Reports must point to evidence Hermes really read. That doesn't make its
conclusion right, so review it before you act.

Logs and files can contain private data, and Hermes sends what it reads to its AI
model. Only approve data you are happy to share with it.

### Hermes tools

Choose tools in `investigator/runtime/config.yaml`:

| Tool | Reads | Also needs |
| --- | --- | --- |
| `hermes-lab-aws` | S3 files | |
| `hermes-cloudwatch` | Logs | |
| `hermes-pipeline-health` | Delivery checks | |
| `hermes-cloudtrail` | AWS change history | `resource_names` in the same file |
| `hermes-sqs` | Queue settings and counts | `sqs_queue_arns` |
| `hermes-lambda` | Function settings, not code or secrets | `lambda_function_arns` |

To let Hermes see which queue feeds a function, also set
`lambda_event_source_mappings`.
