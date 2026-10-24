# The one instance: IMDSv2 only, no key pair, no inbound rule, an encrypted gp3 disk, and the
# cost safeguards that do not depend on anything else running (docs/runbook.md).

resource "aws_instance" "host" {
  ami                                  = var.ami_id
  instance_type                        = var.instance_type
  subnet_id                            = aws_subnet.public.id
  vpc_security_group_ids               = [aws_security_group.instance.id]
  iam_instance_profile                 = aws_iam_instance_profile.instance.name
  associate_public_ip_address          = true # outbound only (no NAT gateway); nothing listens
  instance_initiated_shutdown_behavior = "stop"
  monitoring                           = false # detailed monitoring is billed
  disable_api_termination              = false
  user_data_replace_on_change          = true

  # The host-level files are the repository's own (infrastructure/aws/host), so the tests and
  # ShellCheck see exactly what the instance runs.
  user_data = templatefile("${path.module}/user_data.sh.tftpl", {
    environment        = var.name
    region             = var.region
    registry           = var.registry
    max_lifetime_hours = var.max_lifetime_hours
    expires_on         = var.expires_on
    compose_version    = var.compose_version
    compose_sha256     = var.compose_sha256
    imds_guard         = file("${local.host_files}/ada-imds-guard.sh")
    secrets_gate       = file("${local.host_files}/ada-secrets-gate.sh")
    docker_dropin      = file("${local.host_files}/docker-ada.conf")
    guard_service      = file("${local.host_files}/ada-imds-guard.service")
    guard_timer        = file("${local.host_files}/ada-imds-guard.timer")
    install_bundle     = file("${local.host_files}/ada-install-bundle.sh")
  })

  # The first boot downloads packages and the Compose plugin: the route out must exist first,
  # and the role's permissions with it (the SSM agent registers as soon as it starts).
  depends_on = [aws_route_table_association.public, aws_vpc_endpoint.s3, aws_iam_role_policy.instance]

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required" # IMDSv2 only
    http_put_response_hop_limit = 2          # containers on the app network (the IMDS guard limits which)
    http_protocol_ipv6          = "disabled"
    instance_metadata_tags      = "disabled"
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_volume_gib
    encrypted             = true
    delete_on_termination = true
    tags                  = merge(local.tags, { Name = "${local.prefix}-root" })
  }

  tags = merge(local.tags, { Name = local.prefix })

  lifecycle {
    precondition {
      condition     = contains(var.allowed_instance_types, var.instance_type)
      error_message = "D12: ${var.instance_type} is not an approved instance type; a different size needs the owner's approval."
    }
  }
}

# Stop the instance when it has sat idle for two hours (an alarm action: no charge besides the alarm).
resource "aws_cloudwatch_metric_alarm" "idle_stop" {
  alarm_name          = "${local.prefix}-idle-stop"
  alarm_description   = "Stops the instance after two idle hours (CPU under 2 %)."
  namespace           = "AWS/EC2"
  metric_name         = "CPUUtilization"
  dimensions          = { InstanceId = aws_instance.host.id }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 24
  threshold           = 2
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = ["arn:${local.partition}:automate:${var.region}:ec2:stop", aws_sns_topic.alerts.arn]
  tags                = local.tags
}
