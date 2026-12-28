# Setup

Run commands on your local machine from the repository root. For EC2
provisioning, you'll need Terraform 1.5.7+, AWS CLI, Python 3.14, a deployment
profile, and an SSH key pair. Local runtime and test requirements are below.

## Local Docker runtime

Install Docker Engine or Docker Desktop with Compose v2. Give Docker at least
8 GiB of memory and 4 CPUs. The runtime host uses Amazon Linux 2023 with
Python 3.14 and runs on your Docker host's native architecture. The first build
can take several minutes. No incoming ports are published. With Hermes enabled,
Docker also downloads the native variant of the pinned Hermes image used on EC2.

The trusted host container runs systemd and its own Docker daemon, which requires
privileged mode and a private cgroup namespace. It does not mount your local
machine's Docker socket. Hermes and its tools retain their existing container
isolation, private network, resource limits, and blocked metadata access.

You still need real, approved AWS evidence resources. S3, SQS, Lambda, and
CloudWatch run in AWS. Local execution covers collection, detection, and events,
plus investigations, chat, and report delivery when Hermes is enabled. AWS Backup and
the EC2 CloudWatch health metric apply only to EC2; local health is saved and
logged inside the container.

Install Make and AWS CLI v2. Local Python and `.venv` are optional; setup,
validation, and runtime Python commands run in containers. Choose an explicit
nondefault AWS profile with access to your evidence resources.
You can use existing resources without provisioning EC2 or running Terraform.
On your local machine, create your private resource configuration:

```bash
mkdir -p .local
cp runtime.example.yaml .local/runtime.yaml
```

Edit `.local/runtime.yaml` with the approved account, region, bucket, and log
groups. Leave `hermes_enabled: false` to run monitoring alone, or see
[enabling Hermes](#enable-hermes). Credentials stay in your AWS
profile. Leave `authentication: {}` to use that profile's permissions directly.
If you want a separate IAM permission boundary, set
`authentication.assume_role_arn` to an existing role that trusts your principal.
Role assumption is optional. Your profile can itself use SSO, static keys, or
its own role configuration.

Authenticate the selected profile as needed, then configure and start:

```bash
make configure AWS_PROFILE=YOUR_PROFILE
make up
```

`make up` stays in the foreground and streams build, startup, and service logs.
Wait for `Local host installed with the shared runtime services.`, then open
another terminal on your local machine at the repository root:

```bash
make status
make events
```

Press Ctrl+C in the `make up` terminal to stop the runtime host and any
nested containers. Shutdown can take up to 90 seconds. Saved state stays in
Docker volumes; run `make up` again to restart.

For SSO, run `aws sso login --profile YOUR_PROFILE` first. `configure` uses AWS
CLI on your local machine to export that explicit profile, including SSO or
`credential_process` authentication. A disposable setup container validates the
resource configuration and any tool selection, verifies the account and principal,
and optionally assumes your configured role. It writes approved configuration
and a credential snapshot to ignored `.local/docker/` with private file
permissions. Temporary input files are removed when the command exits.
Hermes receives neither those credentials nor the host's Docker socket. Your
AWS profile files, SSO cache, and SSH keys stay on your local machine.

To choose another private resource file:

```bash
make configure AWS_PROFILE=YOUR_PROFILE CONFIG_SOURCE=/path/to/runtime.yaml
```

If this checkout already has agent Terraform state, you can seed the resource
file from its saved outputs once. This reads existing state without applying
infrastructure changes. It replaces `.local/runtime.yaml`; later configuration
uses that file without Terraform:

```bash
make configure AWS_PROFILE=YOUR_PROFILE FROM_TERRAFORM=1
```

The import copies resource allowlists, leaves role assumption unset, and disables
report delivery. To enable SNS delivery, set `notifications.enabled: true` and
`notifications.topic_arn` in your resource file. The topic must belong to the
approved account and region, and the selected profile needs publish permission.
Configuration errors report safe categories; credentials and provider error
bodies stay private.

For daily controls and credential refresh, see
[local operations](OPERATIONS.md#local-container-controls).

### Enable Hermes

Hermes is optional and off by default. To add investigations and chat:

1. Set `hermes_enabled: true` in `.local/runtime.yaml`. For EC2, set
   `hermes_enabled = true` in the agent `terraform.tfvars`, then review and apply
   the plan.
2. Choose [tool packages](ACCESS.md#tool-packages) in
   `investigator/runtime/config.yaml`. Optional tools need matching allowlists.
3. Activate the change. Locally, run `make configure AWS_PROFILE=YOUR_PROFILE` and
   `make up`. For EC2, [deploy the runtime](#deploy-the-runtime).
4. Authenticate once. Locally, run `make login` while the runtime is up. On EC2,
   use the login step in [the deployment section](#deploy-the-runtime). The two
   logins are independent.

Hermes starts with warning and bad events from the preceding 24 hours. To turn
it off, set the flag to false and activate again. Monitoring continues, and
Hermes findings, login, and attempt history stay on disk.

### Tests and checks

For tests and formatting checks, Docker alone is enough:

```bash
make test
make check
make format
```

Tests and checks use disposable, unprivileged containers with no network, AWS
credentials, or runtime volumes. `make check` checks formatting, lint, and
Python compilation. `make format` uses the same image and isolation settings
with your checkout mounted to format and fix lint.
Image builds need network access to install dependencies. See the README for
the [optional editor environment](../README.md#development).

`make up` rebuilds and activates source changes while
preserving saved state and pause intent. Rebuild the image after editing source;
the runtime does not bind-mount your checkout.

## Provision AWS

The Terraform roots are independent: each has its own inputs, provider, and state.

| Root | Owns |
| --- | --- |
| `infra/aws-agent` | EC2, network, IAM, report email, health, backups |
| `infra/aws-pipeline` | S3, SQS, Lambdas, logs, Scheduler |

Neither reads the other's configuration or state. You can deploy/remove either
separately. Agent evidence locations may come from any system; current access
supports one bucket's `input/`, `output/`, and `runs/` prefixes and one log group.

Confirm each deployment account with its explicit profile:

```bash
aws sso login --profile YOUR_PROFILE
aws sts get-caller-identity --profile YOUR_PROFILE --query Account --output text
```

For a new checkout, copy each `terraform.tfvars.example` to ignored
`terraform.tfvars`. Set `aws_profile`, `expected_account_id`, `aws_region`,
and `project_name` independently.

The optional synthetic pipeline needs S3, SQS, IAM, Lambda, Scheduler, CloudWatch,
and `iam:PassRole`. Keep generation disabled until smoke tests pass:

```bash
terraform -chdir=infra/aws-pipeline init
terraform -chdir=infra/aws-pipeline fmt -check
terraform -chdir=infra/aws-pipeline validate
terraform -chdir=infra/aws-pipeline plan -out=pipeline.tfplan
terraform -chdir=infra/aws-pipeline show pipeline.tfplan
```

Review the saved plan, then apply:

```bash
terraform -chdir=infra/aws-pipeline apply pipeline.tfplan
```

Inspect identifiers with `terraform -chdir=infra/aws-pipeline output -json pipeline`.
Enter its bucket/log group explicitly in the agent inputs; the roots do not
connect automatically.

Configure the agent:

| Input | Value |
| --- | --- |
| `ssh_key_name` | Existing EC2 key pair, or use `ssh_public_key_path` |
| `ssh_cidr` | Trusted public IPv4 `/32`; wider than `/24` is rejected |
| `ami_id` | Reviewed Amazon Linux 2023 x86_64 image |
| `evidence_bucket_name` | Authorized existing bucket |
| `evidence_log_group` | Authorized existing log group |
| `sqs_queue_arns` | Optional exact queue ARNs for `hermes-sqs` |
| `lambda_function_arns` | Optional unqualified function ARNs for `hermes-lambda` |
| `lambda_event_source_mappings` | Optional UUID-to-function/queue bindings for mapping reads |
| `cloudtrail_resource_names` | Optional exact resource names for CloudTrail collection |
| `hermes_enabled` | Set true to install [optional Hermes](#enable-hermes); default false |
| `alert_email` | Optional Hermes report recipient |

For the optional Hermes SQS and Lambda packages, copy queue/function ARNs and mapping
UUIDs from the pipeline Terraform output into your ignored agent
`terraform.tfvars`. The output includes `queue_arn`, `dead_letter_arn`,
`function_arn`, `producer_function_arn`, and `event_source_mapping_id`.
Approve only the resources you want investigated. A mapping entry has this shape
(replace every placeholder with the corresponding output):

```hcl
lambda_event_source_mappings = {
  "MAPPING_UUID" = {
    function_arn = "APPROVED_FUNCTION_ARN"
    queue_arn    = "APPROVED_QUEUE_ARN"
  }
}
```

Enable `hermes-sqs` and/or `hermes-lambda` in the agent YAML, then review the
agent Terraform plan and deploy through the existing workflow. The plan grants
only the selected metadata reads. Each enabled package requires its explicit
resource allowlist; an empty mapping allowlist disables mapping reads.

Agent provisioning needs EC2/VPC, IAM, CloudWatch, SNS, Backup, KMS, and
`iam:PassRole`. Keep keys/SSO tokens outside Terraform. Gateway/dashboard
ports stay closed.

```bash
terraform -chdir=infra/aws-agent init
terraform -chdir=infra/aws-agent fmt -check
terraform -chdir=infra/aws-agent validate
terraform -chdir=infra/aws-agent plan -out=agent.tfplan
terraform -chdir=infra/aws-agent show agent.tfplan
```

Review account, region, SSH source, access, and replacements. Pin any discovered
AMI and regenerate the plan before applying:

```bash
terraform -chdir=infra/aws-agent apply agent.tfplan
```

## Deploy the runtime

Deployment installs the monitoring engine and, when `hermes_enabled` is true,
Hermes with its executor and tools. The initial delivery YAML has no
expectations; configure the schedule and output convention using the
[operations guide](OPERATIONS.md#configure-delivery-expectations).

Installation accepts only the current database and configuration formats.
For breaking changes, discard the affected lab data and recreate it with the
current release. See [fresh lab state](RECOVERY.md#breaking-format-changes).

With Hermes enabled, choose [tool packages](ACCESS.md#tool-packages) in
`investigator/runtime/config.yaml` before planning the agent root. Deployment
rejects selections that differ from saved Terraform outputs before uploading.

Follow [verified SSH setup](OPERATIONS.md#connect-from-your-local-machine).
On the runtime host, check bootstrap:

```bash
sudo cloud-init status --wait
test -f /srv/hermes-lab/bootstrap-complete
docker version
```

Bootstrap installs Python 3.14. On an existing host, install it first:

```bash
sudo dnf install -y --releasever=latest python3.14 python3.14-pip
/usr/bin/python3.14 --version
```

Leave `/usr/bin/python3` alone; project services use `/usr/bin/python3.14`.
Bootstrap edits can replace EC2 via `user_data_replace_on_change`; review plans
and preserve state. Existing hosts can use the install above and deployment below.

On your local machine, adjust the key path:

```bash
python3.14 -m investigator.runtime.deploy --ssh-key ~/.ssh/experiment.pem \
  --known-hosts .local/known_hosts --activate
```

Deployment/recovery read only agent Terraform state. Deployment uses its saved
SSH destination; review a refresh-only plan if stale. Without `--activate`,
source is staged only. Activation:

- Validates your YAML, checkpoints state, and installs the monitoring timers.
- With Hermes enabled, pulls the pinned image (15-minute limit), verifies its
  Python (30-second probe), builds tools, installs the executor and agent
  services, and generates a read-only package manifest for toolset selection.
- With Hermes disabled, removes the agent services and keeps their saved state.
- Preserves pause choice, authentication, and findings.
- Rejects unsupported incident and notification database formats before
  services stop. Recreate affected lab state before activation.

The release includes `observations`, `collector`, `monitor`, `incidents`,
`investigator` (including its capabilities), and `tool_boundary`.
Collection, log rules, and delivery checks run in
`/srv/hermes-lab/collector-venv-py314`, with pinned PyYAML. Their approved
resources are in `/etc/hermes-lab/runtime.json`. Hermes investigation uses host
Python 3.14 and the standard library; its executor has an independent allowlist
in `/etc/hermes-lab/executor.json`.

First installation supplies the source catalog, log rules, and empty delivery
expectations from `monitor/templates/`. The compiler
validates their subscriptions and installs a shared collection plan. Later
activations preserve your YAML. The current formats are catalog version 2,
log-rule version 1, and pipeline-health version 4.

The engine owns `/var/lib/hermes-lab-observations/`. The directory is owned by
`ec2-user`, grouped to `hermes-lab-executor`, with permissions `0750`; its
databases use `0640`. The optional executor can query them without writing. An
independent timer runs each engine job. No pipeline code change or new
dependency is required. Add approved CloudWatch groups through the optional
`collection_log_groups` Terraform input before declaring those catalog sources;
review the IAM plan before applying it. CloudTrail collection needs
explicit `cloudtrail_resource_names`. While the `hermes-cloudtrail` package is
enabled, its names in the agent YAML apply to both.
Lambda uses Python 3.14 too; image changes verify Python before services stop.

On a fresh runtime host, start monitoring:

```bash
sudo labctl start
sudo labctl status
```

With Hermes enabled, log in before starting:

```bash
image=$(cat /srv/hermes-lab/code/investigator/runtime/image.txt)
docker run -it --rm -v /srv/hermes-lab/hermes:/opt/data \
  "$image" auth add openai-codex --no-browser
sudo labctl start
sudo labctl status
```

Approve the device login. If prompted, enable device-code sign-in in ChatGPT
Security Settings, then request a new code. Later logins use `sudo labctl login`.
Keep OAuth files on the runtime host; never borrow another installation's
credentials.

## Enable generation

Time for a smoke test. Invoke the producer with unique `scheduled_at` values
for `scenario: "success"` and `scenario: "malformed"`. Check uploads, SQS, logs,
and output/attempt objects using [Operations](OPERATIONS.md). The processor
expects SQS messages, not Scheduler payloads.

Then set `pipeline_schedule_enabled = true` in the pipeline `terraform.tfvars`
and review/apply a plan. Check agent health, email, and backups separately.

## Access verification

After smoke fixtures exist, run IAM checks from your local machine:

```bash
mkdir -p .local
terraform -chdir=infra/aws-agent output -json investigator > .local/investigator.json
python3.14 -m investigator.runtime.verify_investigator_access policy \
  --profile YOUR_PROFILE --config .local/investigator.json
```

Write/delete checks use IAM simulation, which can differ from live behavior.
After EC2 deployment, run live IAM checks on the runtime host:

```bash
cd /srv/hermes-lab/code
python3.14 -m investigator.runtime.verify_investigator_access live \
  --config /srv/hermes-lab/investigator.json
```

These use the host role, sample at most 1 KiB/prefix, test allowed/denied reads,
and never print credentials.

With Hermes enabled, full activation includes the executor. For a separate update or isolated plugin
check of an installed Hermes runtime, run on your local machine:

```bash
python3.14 -m investigator.runtime.deploy_executor \
  --ssh-key ~/.ssh/experiment.pem --known-hosts .local/known_hosts
python3.14 -m investigator.runtime.deploy_plugin \
  --ssh-key ~/.ssh/experiment.pem --known-hosts .local/known_hosts
```

Executor releases go under `/opt/hermes-lab-executor/`; plugin checks stage under
`/opt/hermes-lab-plugins/releases/`. Discovery/dispatch uses a short-lived context
in a network-isolated container, with no provider credentials or model calls.
Cleanup revokes access. Both commands preserve runtime/pause state.

On the runtime host, verify the executor:

```bash
sudo systemctl is-active hermes-lab-executor.service
sudo sh -c 'cd /opt/hermes-lab-executor/code && python3.14 -m investigator.runtime.verify_executor'
```

Checks cover reads, denials, bounds, budgets, receipts, and revocation.
`--restart-check` also restarts it to verify old-token denial.
