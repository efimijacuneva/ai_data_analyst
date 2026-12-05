output "registry" {
  description = "The ECR registry host (images: <registry>/<repository>:sha-<commit>)."
  value       = "${local.account}.dkr.ecr.${var.region}.amazonaws.com"
}

output "repository_arns" {
  value = { for name, r in aws_ecr_repository.this : name => r.arn }
}

output "session_log_group" {
  value = aws_cloudwatch_log_group.sessions.name
}
