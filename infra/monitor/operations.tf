variable "alert_email" {
  description = "Where to email alerts. AWS asks you to confirm the address first."
  type        = string
  sensitive   = true
  default     = null
}

resource "aws_sns_topic" "alerts" {
  name = "${var.project_name}-alerts"
}

resource "aws_sns_topic_subscription" "email" {
  count     = nonsensitive(var.alert_email != null) ? 1 : 0
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

resource "aws_sns_topic_policy" "alerts" {
  arn = aws_sns_topic.alerts.arn
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow", Principal = { Service = "cloudwatch.amazonaws.com" }
      Action    = "SNS:Publish", Resource = aws_sns_topic.alerts.arn
      Condition = { StringEquals = { "aws:SourceAccount" = var.expected_account_id } }
    }]
  })
}

resource "aws_cloudwatch_metric_alarm" "host" {
  alarm_name          = "${var.project_name}-server-down"
  alarm_description   = "The monitor's EC2 server is down or failing AWS checks."
  namespace           = "AWS/EC2"
  metric_name         = "StatusCheckFailed"
  dimensions          = { InstanceId = aws_instance.monitor.id }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 2
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "monitor" {
  alarm_name          = "${var.project_name}-not-healthy"
  alarm_description   = "The monitor stopped, or reports a problem with itself. Run its status command."
  namespace           = local.heartbeat_metrics
  metric_name         = "Healthy"
  dimensions          = { Monitor = var.project_name }
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 5
  datapoints_to_alarm = 3
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}

resource "aws_kms_key" "backups" {
  description             = "Data Pipeline Monitor backups"
  enable_key_rotation     = true
  deletion_window_in_days = 7
}

resource "aws_kms_alias" "backups" {
  name          = "alias/${var.project_name}-backups"
  target_key_id = aws_kms_key.backups.key_id
}

resource "aws_backup_vault" "monitor" {
  name = "${var.project_name}-state"
  # A customer-managed key supports encrypted EBS recovery-point copies.
  kms_key_arn   = aws_kms_key.backups.arn
  force_destroy = false
}

resource "aws_iam_role" "backup" {
  name = "${var.project_name}-backup"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "backup.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy_attachment" "backup" {
  role       = aws_iam_role.backup.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AWSBackupServiceRolePolicyForBackup"
}

resource "aws_iam_role" "restore" {
  name               = "${var.project_name}-restore"
  assume_role_policy = aws_iam_role.backup.assume_role_policy
}

resource "aws_iam_role_policy_attachment" "restore" {
  role       = aws_iam_role.restore.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AWSBackupServiceRolePolicyForRestores"
}

resource "aws_backup_plan" "monitor" {
  name = "${var.project_name}-daily-state"
  rule {
    rule_name         = "daily-root-volume"
    target_vault_name = aws_backup_vault.monitor.name
    schedule          = "cron(0 2 * * ? *)"
    start_window      = 60
    completion_window = 180
    lifecycle {
      delete_after = 7
    }
  }
}

resource "aws_backup_selection" "monitor" {
  name         = "${var.project_name}-root-volume"
  plan_id      = aws_backup_plan.monitor.id
  iam_role_arn = aws_iam_role.backup.arn
  resources    = ["arn:${data.aws_partition.current.partition}:ec2:${var.aws_region}:${var.expected_account_id}:volume/${aws_instance.monitor.root_block_device[0].volume_id}"]
  depends_on   = [aws_iam_role_policy_attachment.backup]
}

resource "aws_cloudwatch_metric_alarm" "backups" {
  alarm_name          = "${var.project_name}-backup-failed"
  alarm_description   = "A backup of the monitor's disk failed."
  namespace           = "AWS/Backup"
  metric_name         = "NumberOfBackupJobsFailed"
  dimensions          = { BackupVaultName = aws_backup_vault.monitor.name }
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}
