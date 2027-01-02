# Daily use

Run these from the project folder on your computer.

## Main commands

| Do this | On your computer | On the EC2 server |
| --- | --- | --- |
| See if it is healthy | `make status` | `make server ARGS="status"` |
| See events | `make events` | `make server ARGS="events"` |
| See its messages | `make logs` | `make server-logs` |
| Stop | `make down` | `make server-stop` |
| Start | `make up` | `make server-start` |
| Change what it may read | `make connect` | [See how](ACCESS.md#approve-what-it-can-read) |
| Use a changed `settings.yaml` | `make restart` | `make deploy` |

`make up`, `make deploy`, and `make server` need your AWS profile. The server ones also
need your key. To avoid typing them each time, set them once in your terminal:

```bash
export AWS_PROFILE=YOUR_PROFILE SSH_KEY=~/.ssh/YOUR_KEY.pem
```

Stopping the monitor does not stop your pipelines or your AWS costs.

## Read events

```bash
make events ARGS="--level bad"
make events ARGS="--current --level bad"
make events ARGS="--thing incoming/orders-123.json"
```

Each event has a `trace`: what happened to that file or order, step by step, with the
[values you keep](ENGINE.md#example). It goes on after the problem, so you can see if a
late file did arrive. It has at most ten steps before the event and ten after. If some are
left out, `trace_complete` is `false`.

`--current` leaves out what was fixed since. `--thing` shows everything about one file,
order, or other thing. Add `--limit 50` to see more. On the server, use
`make server ARGS="events --level bad"`.

## Alerts

On EC2, set `alert_email` in `infra/monitor/terraform.tfvars`, apply the plan, and
confirm the email from AWS. You get an email when:

- a pipeline has a bad event, or recovers from one. The first comes right away. After
  that you get at most one an hour, with everything new in it. Equal problems are
  grouped, with the steps of the newest things, and anything that recovered is marked FIXED.
- the monitor stops, or can't do its job.
- the server is down, or a backup fails.

Warnings are saved as events but not emailed. A new definition starts by reading the last
hour, or its `lookback`, so its first email can be about that time. Stopping the monitor
yourself also sends an email.

To get pipeline alerts from your own computer too, add `alerts` to
[`settings.yaml`](SETUP.md#settings).

## Change what is monitored

Each [definition](ENGINE.md) has a name, a draft, and numbered versions. The monitor only
follows the live version. You can have several definitions, and they never affect each
other.

1. Save your YAML as a draft. It tells you about mistakes:

   ```bash
   make draft NAME=orders FILE=orders.yaml
   ```

2. See what it would have said about the last hours. Nothing is saved or sent:

   ```bash
   make try NAME=orders ARGS="--last 6h"
   ```

   If `complete` is `false`, it ran out of time. Try fewer hours.

3. Make it live. The monitor notices within a minute:

   ```bash
   make publish NAME=orders
   ```

To go back, use `make publish NAME=orders ARGS="--version 1"`. To stop, use
`make stop NAME=orders`. `make definitions` lists everything.

On the server, use the same commands:

```bash
make server ARGS="draft orders" < orders.yaml
make server ARGS="try orders --last 6h"
make server ARGS="publish orders"
```

## Let an AI do it

An AI app that supports MCP, such as Claude Code, can write, try, and publish definitions
for you. Connect it once, from the project folder on your computer, with the monitor
running:

```bash
claude mcp add pipeline-monitor -- make -sC "$PWD" mcp
```

Or connect it to the monitor on the server:

```bash
claude mcp add pipeline-monitor-server -- make -sC "$PWD" mcp-server \
  AWS_PROFILE=YOUR_PROFILE SSH_KEY="$HOME/.ssh/YOUR_KEY.pem"
```

Then ask for what you want, such as "Watch our orders. Each one must be in the warehouse
within 20 minutes of being placed."

| Tool | What it does |
| --- | --- |
| `guide`, `readers` | Explains the YAML, and lists what you approved |
| `sample` | Reads a few real records |
| `save_draft`, `discard_draft` | Saves a draft and lists its mistakes, or throws it away |
| `try_draft` | Runs a draft over past time |
| `publish`, `stop` | Makes a definition live, or stops following it |
| `list_definitions`, `show_definition` | Shows what is saved |
| `events`, `status` | Shows what was found, and if the monitor is healthy |

`publish` and `stop` change what you get alerts about. To approve those yourself, leave
them out of the tools that your AI app may use without asking. No tool can change
a connector, but the AI sees the records it reads. See
[access and safety](ACCESS.md#what-an-ai-can-do).

If it can't connect, update your AI app first. It needs MCP version 2026-07-28. Then run
`make mcp` yourself. It should wait and print nothing. Press
Ctrl+C to stop.

## Renew your AWS sign-in

The monitor on your computer uses a copy of your sign-in, which can expire. The server
has its own and never needs this.

```bash
aws sso login --profile YOUR_PROFILE
make credentials AWS_PROFILE=YOUR_PROFILE
```

Skip the first line if you don't use AWS SSO.

## Turn the server off and on

You pay for the server while it is on, and for its disk while it is off.

```bash
aws ec2 stop-instances --profile YOUR_PROFILE --region us-east-1 \
  --instance-ids "$(terraform -chdir=infra/monitor output -raw instance_id)"
```

Use `start-instances` to turn it back on. The monitor starts by itself. You get an
email that it is down.

## The mock pipeline

To start or stop making files, set `pipeline_schedule_enabled` in
`infra/pipelines/s3-sqs-lambda/terraform.tfvars`, then review and apply the plan:

```bash
terraform -chdir=infra/pipelines/s3-sqs-lambda plan -out=pipeline.tfplan
terraform -chdir=infra/pipelines/s3-sqs-lambda apply pipeline.tfplan
```

If you stop it, the monitor reports its files as missing. That is what it is for. To stop
that too, run `make stop NAME=mock_orders`.

### What the mock pipeline does

The last digit of the minute tells you what happens, so 10:04 and 10:14 both fail to
load. Each file is checked about five minutes after it is due.

| Minute ends in | What happens | Event |
| --- | --- | --- |
| 0, 2, 5 | A normal file | good |
| 1 | Too few rows | bad |
| 3 | More rows than usual | warning |
| 4 | The loader fails, so nothing arrives | bad |
| 6 | The file arrives 7 minutes late | bad, then good |
| 7 | A field is missing in some rows | bad |
| 8 | A negative amount, which the loader logs | warning |
| 9 | Wrong values, fixed 8 minutes later | bad, then good |

Once an hour, at minute 55, the file is archived so it can't be opened. That gives a
warning.

Every load also writes a small CSV summary and a log line. Both are checked too, so one
minute can give several events. The rules are in
`infra/pipelines/s3-sqs-lambda/pipelines.yaml`.

To watch it load files:

```bash
aws logs tail /aws/lambda/mock-s3-sqs-lambda-loader \
  --profile YOUR_PROFILE --region us-east-1 --since 10m --follow
```

## Test with many files

The `lambda-s3` mock pipeline writes as many files as you ask for, until a time you
choose. Out of every 100 files, one is never written and one has half its rows. Both
should give a `bad` event, and nothing else should.

1. In `infra/pipelines/lambda-s3`, copy `terraform.tfvars.example` to
   `terraform.tfvars` and fill it in. Set `stop_at` to an hour from now, in UTC:

   ```bash
   terraform -chdir=infra/pipelines/lambda-s3 init
   terraform -chdir=infra/pipelines/lambda-s3 plan -out=pipeline.tfplan
   terraform -chdir=infra/pipelines/lambda-s3 apply pipeline.tfplan
   ```

2. Let the monitor read it. Add its bucket and log group to your connector. For EC2, add
   them to `collection_buckets` and `collection_log_groups` in
   `infra/monitor/terraform.tfvars`, apply the plan, and run `make deploy`.

3. Publish `infra/pipelines/lambda-s3/pipelines.yaml` with your account ID in it, as in
   [setup](SETUP.md#add-the-mock-pipeline). Name it `mock_volume`. With alerts on, you
   get emails about the broken files.

4. Run `status` every few minutes. Under `mock_volume`, look at `read_through` for
   `files`. If it falls further and further behind the clock, there is more than the
   monitor can handle.

Then raise `files_per_minute` or `rows_per_file`, set a new `stop_at`, and apply again. Once
`stop_at` has passed, set a new time or `""` before you apply, or AWS refuses it.

To delete it, run `make stop NAME=mock_volume`, empty its bucket, then run:

```bash
terraform -chdir=infra/pipelines/lambda-s3 destroy
```

## If something looks wrong

Run the status command. It lists any issues. Then look at the messages with
`make logs` or `make server-logs`.

| Issue | What to do |
| --- | --- |
| `node_unreadable` | The reason is shown. `not_found` means it doesn't exist. Otherwise, check the sign-in and what it may read. Nothing is called missing until it works again. |
| `definition_refused` | No connector allows what a definition uses. The messages say what. |
| `settings_refused` | Alerts or the heartbeat can't use their connector. The reason is shown. |
| `checks_of_NAME_failed` | Look at the messages for the reason |
| `alerts_failed`, `heartbeat_failed` | Check that the AWS sign-in may send them |
| `low_disk` | Less than 1 GB is free |
| `monitor_stopped` | Start it again |

`status` also shows how far each node was read. `records_without_id` means that your YAML
looks for an ID that those records don't have.

If `make server` can't connect, check that `ssh_cidr` still matches your IP address.

## Start fresh

This deletes all events and saved definitions on your computer. Your connectors stay. Keep your own copy of
the YAML files.

```bash
make down
docker volume rm hermes-data-reliability_data
```

To delete the connectors too, also remove `hermes-data-reliability_access`.
