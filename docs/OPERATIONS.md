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
| Use a changed YAML | `make restart` | `make deploy` |

`make up`, `make deploy`, and `make server` need your AWS profile. The server ones also
need your key. To avoid typing them each time, set them once in your terminal:

```bash
export AWS_PROFILE=YOUR_PROFILE SSH_KEY=~/.ssh/YOUR_KEY.pem
```

Stopping the monitor does not stop your pipelines or your AWS costs.

## Read events

```bash
make events ARGS="--level bad"
make events ARGS="--subject daily_orders --details"
```

Add `--limit 50` to see more. On the server, use
`make server ARGS="events --level bad"`.

## Alerts

On EC2, set `alert_email` in `infra/monitor/terraform.tfvars`, apply the plan, and
confirm the email from AWS. You get an email when:

- a pipeline has a bad event, or recovers from one. The first comes right away. After
  that you get at most one an hour, with everything new in it. Repeats share one line,
  and anything that recovered is marked FIXED.
- the monitor stops, or can't do its job.
- the server is down, or a backup fails.

Warnings are saved as events but not emailed. Stopping the monitor yourself also sends
an email.

To get pipeline alerts from your own computer too, set `alert_topic_arn` in
`access.yaml`.

## Change what is monitored

Edit `.local/monitor/config/pipelines.yaml`, then run `make restart`, or `make deploy`
for the server. Your file is checked first. If there is a mistake, the monitor keeps
running with the old one.

To test your `problems` on some log text:

```bash
docker compose run --rm -v "$PWD/example-log.txt:/log.txt:ro" monitor \
  try-rule --log loader_logs --text /log.txt
```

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

If you stop it, the monitor reports its files as missing. That is what it is for.

### What the mock pipeline does

The last digit of the minute tells you what happens, so 10:04 and 10:14 both fail to
load. Each file is checked about five minutes after it is due.

| Minute ends in | What happens | Event |
| --- | --- | --- |
| 0, 2, 5 | A normal file | good |
| 1 | Too few rows | bad |
| 3 | More rows than usual | warning |
| 4 | The loader fails, so nothing arrives | bad, a few times as it retries |
| 6 | The file arrives 7 minutes late | bad, then good |
| 7 | A field is missing in some rows | bad |
| 8 | A negative amount, which the loader logs | warning |
| 9 | Wrong values, fixed 8 minutes later | bad, then good within 15 minutes |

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

## If something looks wrong

Run the status command. It lists any issues. Then look at the messages with
`make logs` or `make server-logs`.

| Issue | What to do |
| --- | --- |
| `log_not_collected` | `not_found` means the log group doesn't exist. Otherwise, check your AWS sign-in and what it may read. |
| `log_rules_failed` | Check your `problems`. A pattern may be too slow. |
| `log_rules_retention_gap` | Some logs were too old to check when the monitor came back. It carries on. |
| `delivery_checks_failed` | Look at the messages for the reason |
| `alerts_failed`, `heartbeat_failed` | Check that the AWS sign-in may send them |
| `low_disk` | Less than 1 GB is free |
| `monitor_stopped` | Start it again |

If `make server` can't connect, check that `ssh_cidr` still matches your IP address.

## Start fresh

This deletes all saved logs and events on your computer. Your YAML stays.

```bash
make down
docker volume rm hermes-data-reliability_data
```
