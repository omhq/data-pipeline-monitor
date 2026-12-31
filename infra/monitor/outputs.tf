output "instance_id" {
  description = "EC2 server that runs the monitor container."
  value       = aws_instance.monitor.id
}

output "region" {
  value = var.aws_region
}

output "account_id" {
  value = var.expected_account_id
}

output "repository_url" {
  description = "ECR repository for the monitor image."
  value       = aws_ecr_repository.monitor.repository_url
}

output "access" {
  description = "The server's access.yaml. It holds no secrets."
  value = {
    version = 1
    connections = {
      aws = {
        kind       = "aws"
        account_id = var.expected_account_id
        region     = var.aws_region
        authentication = {
          source        = "instance"
          principal_arn = aws_iam_role.monitor.arn
        }
        log_groups = local.approved_logs
        folders    = [for prefix in local.evidence_prefixes : "${var.evidence_bucket_name}/${prefix}/"]
      }
    }
    alerts = {
      connection = "aws"
      topic_arn  = aws_sns_topic.alerts.arn
    }
    heartbeat = {
      connection = "aws"
      name       = var.project_name
    }
  }
}

output "operations" {
  description = "Identifiers for backup and restore."
  value = {
    account_id        = var.expected_account_id
    region            = var.aws_region
    root_volume_id    = aws_instance.monitor.root_block_device[0].volume_id
    availability_zone = aws_instance.monitor.availability_zone
    backup_vault      = aws_backup_vault.monitor.name
    backup_role_arn   = aws_iam_role.backup.arn
    restore_role_arn  = aws_iam_role.restore.arn
  }
}
