# Logs, metrics from logs, and alarms (docs/aws.md, "Monitoring"). The metric filters publish
# only when an event happens (no default value), so quiet metrics cost nothing; alarms on events
# treat missing data as fine, the daily backup's as a failure.

resource "aws_cloudwatch_log_group" "containers" {
  name              = local.log_containers
  retention_in_days = var.log_retention_days
  tags              = local.tags
}

resource "aws_cloudwatch_log_group" "host" {
  name              = local.log_host
  retention_in_days = var.log_retention_days
  tags              = local.tags
}

resource "aws_sns_topic" "alerts" {
  name = "${local.prefix}-alerts"
  tags = local.tags
}

resource "aws_sns_topic_subscription" "email" {
  count     = var.alert_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email # the owner confirms the subscription email (D18)
}

locals {
  # name => [log group, filter pattern, metric]
  filters = {
    kernel_oom           = [local.log_host, "\"ada-event kernel_oom\"", "oom_events"]
    docker_oom           = [local.log_host, "\"ada-event docker_oom\"", "oom_events"]
    container_exit       = [local.log_host, "\"ada-event docker_die\" -\"exitcode=0\"", "container_exits"]
    backup_succeeded     = [local.log_host, "\"ada-event backup_succeeded\"", "backup_succeeded"]
    backup_failed        = [local.log_host, "\"ada-event backup_failed\"", "backup_failed"]
    deploy_failed        = [local.log_host, "\"ada-event deploy_failed\"", "deploy_failed"]
    switch_failed        = [local.log_host, "?\"ada-event bootstrap_failed\" ?\"ada-event rollback_failed\" ?\"ada-event recover_failed\"", "deploy_failed"]
    imds_guard_restored  = [local.log_host, "\"ada-event imds_guard_restored\"", "imds_guard_restored"]
    host_failed          = [local.log_host, "\"ada-event host_failed\"", "host_failed"]
    docker_held          = [local.log_host, "\"ada-event docker_held\"", "host_failed"]
    autostop             = [local.log_host, "\"ada-event autostop\"", "autostop"]
    admission_critical   = [local.log_containers, "{ ($.message = \"admission_stop_overdue\") || ($.message = \"isolated_step_not_stopped\") }", "admission_critical"]
    admission_store_down = [local.log_containers, "{ ($.message = \"admission_rejected\") && ($.reason = \"store_unavailable\") }", "admission_store_unavailable"]
    counter_store_down   = [local.log_containers, "{ $.message = \"counter_store_unavailable\" }", "counter_store_unavailable"]
    http_5xx             = [local.log_containers, "{ ($.message = \"request_completed\") && ($.status_code >= 500) }", "http_5xx"]
  }

  # name => [metric, namespace, statistic, period, evaluation periods, comparison, threshold, missing data]
  alarms = {
    oom                  = ["oom_events", local.namespace, "Sum", 300, 1, "GreaterThanOrEqualToThreshold", 1, "notBreaching"]
    container_exit       = ["container_exits", local.namespace, "Sum", 300, 1, "GreaterThanOrEqualToThreshold", 1, "notBreaching"]
    backup_failed        = ["backup_failed", local.namespace, "Sum", 300, 1, "GreaterThanOrEqualToThreshold", 1, "notBreaching"]
    backup_missing       = ["backup_succeeded", local.namespace, "Sum", 86400, 1, "LessThanThreshold", 1, "breaching"]
    deploy_failed        = ["deploy_failed", local.namespace, "Sum", 300, 1, "GreaterThanOrEqualToThreshold", 1, "notBreaching"]
    imds_guard_restored  = ["imds_guard_restored", local.namespace, "Sum", 300, 1, "GreaterThanOrEqualToThreshold", 1, "notBreaching"]
    host_failed          = ["host_failed", local.namespace, "Sum", 300, 1, "GreaterThanOrEqualToThreshold", 1, "notBreaching"]
    admission_critical   = ["admission_critical", local.namespace, "Sum", 300, 1, "GreaterThanOrEqualToThreshold", 1, "notBreaching"]
    admission_store_down = ["admission_store_unavailable", local.namespace, "Sum", 300, 1, "GreaterThanOrEqualToThreshold", 5, "notBreaching"]
    counter_store_down   = ["counter_store_unavailable", local.namespace, "Sum", 300, 1, "GreaterThanOrEqualToThreshold", 1, "notBreaching"]
    http_5xx             = ["http_5xx", local.namespace, "Sum", 300, 1, "GreaterThanOrEqualToThreshold", 10, "notBreaching"]
  }
}

resource "aws_cloudwatch_log_metric_filter" "this" {
  for_each       = local.filters
  name           = "${local.prefix}-${each.key}"
  log_group_name = each.value[0]
  pattern        = each.value[1]
  metric_transformation {
    name      = each.value[2]
    namespace = local.namespace
    value     = "1"
  }
  depends_on = [aws_cloudwatch_log_group.containers, aws_cloudwatch_log_group.host]
}

resource "aws_cloudwatch_metric_alarm" "events" {
  for_each            = local.alarms
  alarm_name          = "${local.prefix}-${each.key}"
  namespace           = each.value[1]
  metric_name         = each.value[0]
  statistic           = each.value[2]
  period              = each.value[3]
  evaluation_periods  = each.value[4]
  comparison_operator = each.value[5]
  threshold           = each.value[6]
  treat_missing_data  = each.value[7]
  alarm_actions       = [aws_sns_topic.alerts.arn]
  tags                = local.tags
}

# Host metrics from the CloudWatch agent (namespace ADA/<name>, dimension InstanceId).
resource "aws_cloudwatch_metric_alarm" "memory_available" {
  alarm_name          = "${local.prefix}-memory-available"
  alarm_description   = "Available memory under 400 MiB (the acceptance criterion A3) for 5 minutes."
  namespace           = local.namespace
  metric_name         = "mem_available"
  dimensions          = { InstanceId = aws_instance.host.id }
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 5
  comparison_operator = "LessThanThreshold"
  threshold           = 400 * 1024 * 1024
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  tags                = local.tags
}

resource "aws_cloudwatch_metric_alarm" "swap_used" {
  alarm_name          = "${local.prefix}-swap-used"
  alarm_description   = "More than 512 MiB of swap in use (A4) for 10 minutes."
  namespace           = local.namespace
  metric_name         = "swap_used"
  dimensions          = { InstanceId = aws_instance.host.id }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 10
  comparison_operator = "GreaterThanThreshold"
  threshold           = 512 * 1024 * 1024
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  tags                = local.tags
}

resource "aws_cloudwatch_metric_alarm" "disk_used" {
  alarm_name          = "${local.prefix}-disk-used"
  alarm_description   = "Root disk more than 80 % full."
  namespace           = local.namespace
  metric_name         = "disk_used_percent"
  dimensions          = { InstanceId = aws_instance.host.id, path = "/", fstype = "xfs" }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 80
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  tags                = local.tags
}

resource "aws_cloudwatch_metric_alarm" "status_check" {
  alarm_name          = "${local.prefix}-status-check"
  alarm_description   = "The instance or its host fails a status check."
  namespace           = "AWS/EC2"
  metric_name         = "StatusCheckFailed"
  dimensions          = { InstanceId = aws_instance.host.id }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 2
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  tags                = local.tags
}
