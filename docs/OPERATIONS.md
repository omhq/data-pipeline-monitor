# Daily use

“Your local machine” is your computer. The “runtime host” is where the monitor
runs: the EC2 server, or the local Docker container.

## Main commands

| Do this | Local | On the runtime host |
| --- | --- | --- |
| See if it is healthy | `make status` | `sudo labctl status` |
| See events | `make events` | `sudo labctl events` |
| Pause | `make stop` | `sudo labctl pause` |
| Start again | `make start` | `sudo labctl start` |
| Restart after a YAML change | `make restart` | `sudo labctl restart` |
| Chat with Hermes | `make chat` | `sudo labctl chat` |

Locally, `make up` starts everything, Ctrl+C or `make down` stops it, and `make shell`
opens the runtime host.

Pausing does not stop your pipelines or your AWS costs.

## Read events

```bash
sudo labctl events --level bad
sudo labctl events --subject daily_orders --details
```

Use `--limit 50` to see more. Locally, use `make events ARGS="--level bad"`.

## Change what is monitored

On the runtime host, edit the [YAML files](OBSERVATION_CONFIG.md) and restart:

```bash
sudoedit /srv/hermes-lab/observations.yaml
sudoedit /srv/hermes-lab/log-rules.yaml
sudoedit /srv/hermes-lab/pipeline-health.yaml
sudo labctl restart
```

In the local container, use any editor inside `make shell`. Restarting ends any
open Hermes chat.

### Try a log rule

Save some log text in a file on the runtime host and test your rules on it:

```bash
cd /srv/hermes-lab/code
/srv/hermes-lab/collector-venv-py314/bin/python -m monitor.log_rules.preview \
  --definition /srv/hermes-lab/log-rules.yaml \
  --source processor_logs --text /tmp/example-log.txt
```

## Ask Hermes

This needs [Hermes turned on](SETUP.md#turn-on-hermes). Try:

> Find failed loads in the last two hours and explain why they failed.

```bash
sudo labctl chat --lookback-hours 6
```

Type `/exit` to leave. Automatic investigations wait while you chat.

Hermes reports are in `/srv/hermes-lab/findings/reports/`. To get them by email on
EC2, set `alert_email` in the agent `terraform.tfvars`, apply the plan,
[deploy](SETUP.md#install-or-update-the-server), and confirm the email from AWS.
Monitoring events are not emailed.

## Renew your AWS sign-in

If reading AWS stops working locally, your sign-in may have expired:

```bash
aws sso login --profile YOUR_PROFILE
make credentials AWS_PROFILE=YOUR_PROFILE
```

Skip the first line if you don't use AWS SSO.

## Connect to the EC2 server

On your local machine, from the project folder, find the address:

```bash
lab_instance_id=$(terraform -chdir=infra/aws-agent output -raw instance_id)
lab_ip=$(aws ec2 describe-instances \
  --profile YOUR_PROFILE --region us-east-1 \
  --instance-ids "$lab_instance_id" \
  --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
```

Then connect:

```bash
mkdir -p .local
ssh -i ~/.ssh/experiment.pem \
  -o IdentitiesOnly=yes \
  -o UserKnownHostsFile=.local/known_hosts \
  -o StrictHostKeyChecking=yes \
  "ec2-user@$lab_ip"
```

The first time, use `StrictHostKeyChecking=ask` and compare the fingerprint with
the one in the EC2 console's system log. If it times out, check that `ssh_cidr`
still matches your IP address.

### Turn the server off and on

Run `sudo labctl pause` on the server first. Then, on your local machine:

```bash
aws ec2 stop-instances --profile YOUR_PROFILE --region us-east-1 \
  --instance-ids "$lab_instance_id"
```

Use `start-instances` to turn it back on. The address may change. Connect again and
run `sudo labctl start`. You still pay for the disk while it is off.

## The sample pipeline

To start or stop creating sample data, set `pipeline_schedule_enabled` in
`infra/aws-pipeline/terraform.tfvars`, then review and apply the plan:

```bash
terraform -chdir=infra/aws-pipeline plan -out=pipeline.tfplan
terraform -chdir=infra/aws-pipeline apply pipeline.tfplan
```

To watch it load files:

```bash
aws logs tail /aws/lambda/hermes-lab-loader \
  --profile YOUR_PROFILE --region us-east-1 --since 10m --follow
```

### Set up the sample pipeline

The [every-minute example](OBSERVATION_CONFIG.md#every-minute-example) needs a
real run time. Find the log group name (`producer_log_group`) with
`terraform -chdir=infra/aws-pipeline output -json pipeline`, then look up a run:

```bash
aws logs filter-log-events --log-group-name PRODUCER_LOG_GROUP \
  --filter-pattern '{ $.event = "invocation_received" }' \
  --start-time START_TIME_MS --limit 2 --no-paginate \
  --profile YOUR_PROFILE --region us-east-1
```

Use its `scheduled_at` as the `anchor`. Keep the seconds. If the time ends in
`.000Z`, set `timestamp_format: utc_milliseconds`. Update the anchor if you recreate
the schedule.

To check it, hash the exact time. The first 24 characters should match `run_id`:

```bash
printf '%s' 'SCHEDULED_AT' | shasum -a 256
```

## If something looks wrong

Start with `sudo labctl status`. It lists any issues. Then look at the logs on the
runtime host:

```bash
sudo journalctl -u 'hermes-lab-*' --since '1 hour ago' --no-pager
```

| Issue | What to do |
| --- | --- |
| `collector_source_degraded` | Check your AWS sign-in and that the log group is approved. Right after setup, it may still be catching up. |
| `log_rules_degraded` | Check the rules and that logs are being collected |
| `pipeline_health_checks_failed` | Check AWS access to the S3 folder |
| Name ends in `_stopped` | Run `sudo labctl restart` |
| `investigations_exhausted` | Hermes used all its tries. Look at the report folder and logs. |

To retry one Hermes investigation:

```bash
cd /srv/hermes-lab/code
sudo -u ec2-user /usr/bin/python3.14 -m investigator.runtime.investigation_worker \
  --config /etc/hermes-lab/executor.json --retry-incident INCIDENT_ID
```

## Start fresh

To forget old logs and events and start from now:

```bash
sudo labctl reset-collector --since now
```

Use `--since 15m` to include recent logs, up to `24h`. Old data is saved in
`/srv/hermes-lab/checkpoints/` first. Your YAML, delivery history, and Hermes login
stay.
