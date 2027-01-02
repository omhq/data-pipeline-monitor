data "aws_partition" "current" {}

locals {
  partition          = data.aws_partition.current.partition
  approved_buckets   = distinct(concat([var.evidence_bucket_name], var.collection_buckets))
  evidence_prefixes  = ["input", "output", "runs"]
  approved_folders   = [for pair in setproduct(local.approved_buckets, local.evidence_prefixes) : "${pair[0]}/${pair[1]}/"]
  heartbeat_metrics  = "DataPipelineMonitor"
  approved_logs      = distinct(concat([var.evidence_log_group], var.collection_log_groups))
  approved_log_group = "arn:${local.partition}:logs:${var.aws_region}:${var.expected_account_id}:log-group"
}

resource "aws_iam_role" "monitor" {
  name = var.project_name

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "ec2.amazonaws.com" }
    }]
  })
}

resource "aws_iam_instance_profile" "monitor" {
  name = var.project_name
  role = aws_iam_role.monitor.name
}

# The monitor only reads your pipelines.
resource "aws_iam_role_policy" "read_pipelines" {
  name = "read-pipelines"
  role = aws_iam_role.monitor.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = [for bucket in local.approved_buckets : "arn:${local.partition}:s3:::${bucket}"]
        Condition = { StringLike = { "s3:prefix" = [for prefix in local.evidence_prefixes : "${prefix}/*"] } }
      },
      {
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = [for folder in local.approved_folders : "arn:${local.partition}:s3:::${folder}*"]
      },
      {
        Effect   = "Allow"
        Action   = "logs:FilterLogEvents"
        Resource = [for group in local.approved_logs : "${local.approved_log_group}:${group}:*"]
      }
    ]
  })
}

resource "aws_iam_role_policy" "send_alerts" {
  name = "send-alerts"
  role = aws_iam_role.monitor.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "sns:Publish"
        Resource = aws_sns_topic.alerts.arn
      },
      {
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = local.heartbeat_metrics } }
      }
    ]
  })
}

resource "aws_iam_role_policy" "pull_image" {
  name = "pull-image"
  role = aws_iam_role.monitor.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
        Resource = aws_ecr_repository.monitor.arn
      }
    ]
  })
}
