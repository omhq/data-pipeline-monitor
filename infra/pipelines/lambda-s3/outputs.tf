output "pipeline" {
  value = {
    bucket    = aws_s3_bucket.files.id
    log_group = aws_cloudwatch_log_group.writer.name
    function  = aws_lambda_function.writer.function_name
    schedule  = aws_scheduler_schedule.writer.name
    region    = var.aws_region
  }
}
