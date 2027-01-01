data "aws_partition" "current" {}

resource "aws_cloudwatch_log_group" "writer" {
  name              = "/aws/lambda/${var.project_name}-writer"
  retention_in_days = 7
}

resource "aws_iam_role" "writer" {
  name = "${var.project_name}-writer"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "writer" {
  name = "write-files"
  role = aws_iam_role.writer.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["s3:PutObject"]
        Resource = "${aws_s3_bucket.files.arn}/output/*"
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.writer.arn}:*"
      }
    ]
  })
}

data "archive_file" "writer" {
  type        = "zip"
  output_path = "${path.module}/.terraform/writer.zip"

  dynamic "source" {
    for_each = toset([
      "__init__.py",
      "logging_config.py",
      "volume/__init__.py",
      "volume/handler.py",
    ])
    content {
      filename = "pipeline/${source.value}"
      content  = file("${path.module}/../../../pipeline/${source.value}")
    }
  }
}

resource "aws_lambda_function" "writer" {
  function_name    = "${var.project_name}-writer"
  role             = aws_iam_role.writer.arn
  runtime          = "python3.14"
  handler          = "pipeline.volume.handler.handler"
  filename         = data.archive_file.writer.output_path
  source_code_hash = data.archive_file.writer.output_base64sha256
  timeout          = 55   # Done before the next minute starts.
  memory_size      = 1769 # One full processor.
  environment {
    variables = {
      BUCKET           = aws_s3_bucket.files.id
      FILES_PER_MINUTE = tostring(var.files_per_minute)
      ROWS_PER_FILE    = tostring(var.rows_per_file)
    }
  }
  depends_on = [aws_iam_role_policy.writer, aws_cloudwatch_log_group.writer]

  lifecycle {
    precondition {
      condition     = var.files_per_minute * var.rows_per_file <= 5000000
      error_message = "Keep files_per_minute times rows_per_file at 5,000,000 or less. That is about 0.5 GB a minute."
    }
  }
}

resource "aws_lambda_function_event_invoke_config" "writer" {
  function_name                = aws_lambda_function.writer.function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 120
}

resource "aws_iam_role" "scheduler" {
  name = "${var.project_name}-scheduler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "scheduler.amazonaws.com" }
      Condition = {
        StringEquals = { "aws:SourceAccount" = var.expected_account_id }
        ArnEquals    = { "aws:SourceArn" = "arn:${data.aws_partition.current.partition}:scheduler:${var.aws_region}:${var.expected_account_id}:schedule-group/default" }
      }
    }]
  })
}

resource "aws_iam_role_policy" "scheduler" {
  name = "invoke-writer"
  role = aws_iam_role.scheduler.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["lambda:InvokeFunction"]
      Resource = aws_lambda_function.writer.arn
    }]
  })
}

resource "aws_scheduler_schedule" "writer" {
  name                = "${var.project_name}-writer"
  schedule_expression = "cron(* * * * ? *)" # Every minute, on the minute.
  state               = var.stop_at == "" ? "DISABLED" : "ENABLED"
  end_date            = var.stop_at == "" ? null : var.stop_at
  flexible_time_window { mode = "OFF" }
  target {
    arn      = aws_lambda_function.writer.arn
    role_arn = aws_iam_role.scheduler.arn
    # Preserve literal Scheduler tokens; jsonencode escapes the brackets.
    input = "{\"scheduled_at\":\"<aws.scheduler.scheduled-time>\"}"
    retry_policy {
      maximum_event_age_in_seconds = 60
      maximum_retry_attempts       = 0
    }
  }
  depends_on = [
    aws_iam_role_policy.scheduler,
    aws_lambda_function_event_invoke_config.writer,
  ]
}
