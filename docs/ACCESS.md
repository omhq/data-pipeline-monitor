# Access and safety

Pipeline Monitor only reads from AWS. It can't change your pipelines, and it only
reads what you approve.

## Approve what it can read

For local use, edit `.local/runtime.yaml`, then run `make configure` and `make up`
again. For EC2, edit `infra/aws-agent/terraform.tfvars`, review and apply the
plan, then [deploy](SETUP.md#install-or-update-the-server).

| Local setting | EC2 setting | Allows |
| --- | --- | --- |
| `bucket` | `evidence_bucket_name` | One S3 bucket |
| `log_group` | `evidence_log_group` | The main log group |
| `collection_log_groups` | same | More log groups |
| `cloudtrail_resource_names` | same | Change history for these resources |
| `health_resources` | set for you | S3 folders for delivery checks |

For local delivery checks, name the S3 folder:

```yaml
health_resources:
  pipeline_output:
    adapter: s3_object
    bucket: YOUR_BUCKET
    region: us-east-1
    prefix: output/
```

Your YAML rules can only use what is approved here.

Delivery checks look for file names. They only open a file when you add `rows` or
`fields` [rules](OBSERVATION_CONFIG.md#check-what-is-inside) for it, and they never
save its contents.

## Your AWS sign-in

- Locally, it uses the AWS profile you choose, never your default one. For tighter
  control, set `authentication.assume_role_arn` to a read-only role.
- On EC2, it uses the server's own read-only role.
- If the sign-in expires, reading stops until you renew it.

## What Hermes can do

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
