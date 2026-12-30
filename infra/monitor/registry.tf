resource "aws_ecr_repository" "monitor" {
  name                 = var.project_name
  image_tag_mutability = "IMMUTABLE"
  # Images can be rebuilt from Git, so destroying the server removes them too.
  force_delete = true

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "monitor" {
  repository = aws_ecr_repository.monitor.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the five newest images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 5
      }
      action = { type = "expire" }
    }]
  })
}
