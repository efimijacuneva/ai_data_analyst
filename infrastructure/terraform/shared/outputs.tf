output "registry" {
  description = "The ECR registry host (images: <registry>/<repository>:sha-<commit>)."
  value       = "${local.account}.dkr.ecr.${var.region}.amazonaws.com"
}

output "repository_arns" {
  value = { for name, r in aws_ecr_repository.this : name => r.arn }
}

output "deploy_role_arn" {
  description = "GitHub repository variable AWS_DEPLOY_ROLE_ARN (the deploy job, after approval)."
  value       = aws_iam_role.deploy.arn
}

output "release_role_arn" {
  description = "GitHub repository variable AWS_RELEASE_ROLE_ARN (the release job: ECR push and read only)."
  value       = aws_iam_role.release.arn
}

output "session_log_group" {
  value = aws_cloudwatch_log_group.sessions.name
}
