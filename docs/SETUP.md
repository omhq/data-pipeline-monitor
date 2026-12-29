# Setup

Run commands from the project folder on your local machine unless a step says
otherwise. Start locally. Move to EC2 when you want it running all the time.

## Run locally

You need Docker with Compose v2, Make, and AWS CLI v2. Give Docker at least 8 GB of
memory and 4 CPUs. The logs and files it reads stay on AWS.

1. Create your settings file:

   ```bash
   mkdir -p .local
   cp runtime.example.yaml .local/runtime.yaml
   ```

2. Fill in your account, region, bucket, and log group. To check for files, also
   [name their S3 folder](ACCESS.md#approve-what-it-can-read).

3. Sign in to AWS if you need to, then start:

   ```bash
   make configure AWS_PROFILE=YOUR_PROFILE
   make up
   ```

   The first start takes a few minutes. Wait for `Local host installed with the
   shared runtime services.`

4. In a second terminal, check it:

   ```bash
   make status
   make events
   ```

Then [set up your YAML](OBSERVATION_CONFIG.md). Run `make up` again after changing
the code.

The container needs Docker's privileged mode, because it runs its own services
inside. It does not get access to your computer's Docker.

## Turn on Hermes

Hermes is the optional AI agent.

1. Set `hermes_enabled: true` in `.local/runtime.yaml`. On EC2, set
   `hermes_enabled = true` in `infra/aws-agent/terraform.tfvars` and apply the plan.
2. Choose its [tools](ACCESS.md#hermes-tools).
3. Locally, run `make configure AWS_PROFILE=YOUR_PROFILE` and `make up`. On EC2,
   [install again](#install-or-update-the-server).
4. Log in. Locally, run `make login`. On a new EC2 server, run:

   ```bash
   image=$(cat /srv/hermes-lab/code/investigator/runtime/image.txt)
   docker run -it --rm -v /srv/hermes-lab/hermes:/opt/data \
     "$image" auth add openai-codex --no-browser
   sudo labctl start
   ```

   Follow the link it shows. You may need to allow device-code sign-in in your
   ChatGPT security settings. Later, use `sudo labctl login`.

To turn it off, set the value back to `false` and repeat step 3. Monitoring keeps
running and Hermes data is kept.

## Run on EC2

You also need Terraform 1.5.7 or newer, Python 3.14, and an SSH key pair. This
creates AWS resources that cost money.

There are two separate parts:

| Folder | Creates |
| --- | --- |
| `infra/aws-agent` | The server that runs Pipeline Monitor |
| `infra/pipelines` | Optional sample pipelines to test with |

### Create the server

1. Copy `infra/aws-agent/terraform.tfvars.example` to `terraform.tfvars` in the
   same folder. Git ignores your copy.
2. Fill it in. The file explains each setting. Use your own IP address for
   `ssh_cidr`, ending in `/32`, and set `ami_id` to an Amazon Linux 2023 image you
   have reviewed.
3. Create a plan and read it. Check the account and that nothing unexpected is
   replaced or deleted:

   ```bash
   terraform -chdir=infra/aws-agent init
   terraform -chdir=infra/aws-agent plan -out=agent.tfplan
   ```

4. Apply it:

   ```bash
   terraform -chdir=infra/aws-agent apply agent.tfplan
   ```

Replacing the server can delete its data. [Back up](RECOVERY.md) first if a later
plan says it will be replaced.

### Install or update the server

First [connect to the server](OPERATIONS.md#connect-to-the-ec2-server) once, so its
fingerprint is saved. Check that it is ready:

```bash
sudo cloud-init status --wait
```

Then, on your local machine:

```bash
python3.14 -m investigator.runtime.deploy --ssh-key ~/.ssh/experiment.pem \
  --known-hosts .local/known_hosts --activate
```

This keeps your data and YAML. If the monitor was paused, it stays paused. On the
server, start and check it:

```bash
sudo labctl start
sudo labctl status
```

With Hermes on, [log in](#turn-on-hermes) before the first start.

### Add the sample pipeline

Each folder in `infra/pipelines` is one sample pipeline. You can create and delete
each one on its own. There is one today:

| Folder | What it does |
| --- | --- |
| `s3-sqs-lambda` | Writes a file to S3 every minute. A queue passes it to a loader. |

In `infra/pipelines/s3-sqs-lambda`, copy `terraform.tfvars.example` to
`terraform.tfvars` and fill it in. Then plan, review, and apply:

```bash
terraform -chdir=infra/pipelines/s3-sqs-lambda init
terraform -chdir=infra/pipelines/s3-sqs-lambda plan -out=pipeline.tfplan
terraform -chdir=infra/pipelines/s3-sqs-lambda apply pipeline.tfplan
```

Put its bucket and log group in your monitor settings. You can find them with:

```bash
terraform -chdir=infra/pipelines/s3-sqs-lambda output -json pipeline
```

It starts switched off. See [the sample pipeline](OPERATIONS.md#the-sample-pipeline)
to start it.

To delete it, empty its S3 bucket first, then run:

```bash
terraform -chdir=infra/pipelines/s3-sqs-lambda destroy
```
