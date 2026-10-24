output "instance_id" {
  description = "GitHub environment variable ADA_INSTANCE_ID (the deploy workflow's target)."
  value       = aws_instance.host.id
}

output "app_bucket" {
  value = module.app_bucket.id
}

output "backup_bucket" {
  value = module.backup_bucket.id
}

output "restore_role_arn" {
  value = aws_iam_role.restore.arn
}

output "instance_role_arn" {
  value = aws_iam_role.instance.arn
}

output "deploy_document" {
  value = aws_ssm_document.deploy.name
}

output "ops_document" {
  value = aws_ssm_document.ops.name
}

output "alerts_topic_arn" {
  value = aws_sns_topic.alerts.arn
}

output "log_groups" {
  value = [aws_cloudwatch_log_group.containers.name, aws_cloudwatch_log_group.host.name]
}
