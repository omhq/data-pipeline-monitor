# Setup

Data Pipeline Monitor is one container. Start it on your computer. Move it to EC2
when you want it running all the time. Run every command here from the project
folder on your computer.

It needs two things from you:

| What | Where it lives |
| --- | --- |
| What the monitor may read | [Connectors](NODES.md#connectors), which you save in the monitor |
| What healthy looks like | [Definitions](ENGINE.md), which you save in the monitor |

## Run on your computer

You need Docker, Make, and AWS CLI v2. Your logs and files stay on AWS.

1. Copy the example, and fill in your account, log groups, and S3 folders:

   ```bash
   mkdir -p .local
   cp connector.example.yaml .local/aws.yaml
   ```

2. Save it as a connector called `aws`:

   ```bash
   make connect NAME=aws FILE=.local/aws.yaml
   ```

3. Start it:

   ```bash
   make up AWS_PROFILE=YOUR_PROFILE
   ```

4. Tell it [what to monitor](OPERATIONS.md#change-what-is-monitored), or
   [add the mock pipeline](#add-the-mock-pipeline). Then check it:

   ```bash
   make status
   make events
   ```

### Settings

You only need these for email alerts or [Python](NODES.md#python) in definitions. Fill in
the copy, then run `make restart`:

```bash
cp settings.example.yaml .local/monitor/config/settings.yaml
```

## Run on EC2

You also need Terraform 1.5.7 or newer and an EC2 key pair. This creates AWS
resources that cost money.

### Create the server

1. Copy `infra/monitor/terraform.tfvars.example` to `terraform.tfvars` in the same
   folder and fill it in. Git ignores your copy. Use your own IP address for
   `ssh_cidr`, ending in `/32`. Set `alert_email` to get alerts.

2. Create a plan and read it. Check the account, and that nothing unexpected is
   replaced or deleted:

   ```bash
   terraform -chdir=infra/monitor init
   terraform -chdir=infra/monitor plan -out=monitor.tfplan
   ```

3. Apply it:

   ```bash
   terraform -chdir=infra/monitor apply monitor.tfplan
   ```

4. Confirm the email from AWS, or you won't get alerts. You may also get an email
   saying the monitor is not healthy. That is true until you install it.

Replacing the server deletes its events. [Back up](RECOVERY.md) first if a later plan
says it will be replaced.

### Install or update the monitor

```bash
make deploy AWS_PROFILE=YOUR_PROFILE SSH_KEY=~/.ssh/YOUR_KEY.pem
```

This builds the image, stores it in your private AWS registry (ECR), and starts it on the
server. The server gets its own settings and its `aws` connector from Terraform. Your AWS sign-in never
leaves your computer.

Run the same command after changing the access or the code. Events and definitions are
kept. If the new
version doesn't start, the old one comes back.

A new server has no definitions. [Send it yours](OPERATIONS.md#change-what-is-monitored),
then check it:

```bash
make server ARGS="status" AWS_PROFILE=YOUR_PROFILE SSH_KEY=~/.ssh/YOUR_KEY.pem
```

## Add the mock pipeline

Each folder in `infra/pipelines` is one mock pipeline to test with. You can create and
delete each one on its own.

| Folder | What it does |
| --- | --- |
| `s3-sqs-lambda` | Writes a file of orders to S3 every minute. A queue passes it to a loader, which writes the results. Some files are [broken on purpose](OPERATIONS.md#what-the-mock-pipeline-does). |
| `lambda-s3` | Writes many files to S3 every minute, to see [how much the monitor can handle](OPERATIONS.md#test-with-many-files). |

These steps are for `s3-sqs-lambda`:

1. In `infra/pipelines/s3-sqs-lambda`, copy `terraform.tfvars.example` to
   `terraform.tfvars` and fill it in. Set `pipeline_schedule_enabled = true` to start
   making files right away.

2. Plan, review, and apply:

   ```bash
   terraform -chdir=infra/pipelines/s3-sqs-lambda init
   terraform -chdir=infra/pipelines/s3-sqs-lambda plan -out=pipeline.tfplan
   terraform -chdir=infra/pipelines/s3-sqs-lambda apply pipeline.tfplan
   ```

3. Get its `bucket` and `log_group`:

   ```bash
   terraform -chdir=infra/pipelines/s3-sqs-lambda output -json pipeline
   ```

   Add them to your connector, with the bucket as `YOUR_BUCKET/output/`, and save it
   again. For EC2, put them in `infra/monitor/terraform.tfvars`.

4. Start the monitor, then add the pipeline's definition with your account ID in it:

   ```bash
   sed "s/YOUR_ACCOUNT_ID/123456789012/" \
     infra/pipelines/s3-sqs-lambda/pipelines.yaml > .local/mock_orders.yaml
   make draft NAME=mock_orders FILE=.local/mock_orders.yaml
   make publish NAME=mock_orders
   ```

Create the mock pipeline before the monitor, so the monitor doesn't report files that
were never made.

To delete it, empty its S3 bucket first, then run:

```bash
terraform -chdir=infra/pipelines/s3-sqs-lambda destroy
```

## Hermes

Hermes is the optional AI agent. It is moving to its own containers. Until then it
only runs on your computer, in an older container with [older checks](OBSERVATION_CONFIG.md)
of its own. It does not read the events of the monitor above, and it can't run on EC2.

1. Create its settings and fill them in. Set `hermes_enabled: true`:

   ```bash
   cp runtime.example.yaml .local/runtime.yaml
   ```

2. Choose its [tools](ACCESS.md#hermes-tools), then start it. Give Docker at least
   8 GB of memory. It needs Docker's privileged mode.

   ```bash
   make hermes-configure AWS_PROFILE=YOUR_PROFILE
   make hermes-up
   ```

3. In a second terminal, log in and start chatting:

   ```bash
   make hermes-login
   make hermes-chat
   ```
