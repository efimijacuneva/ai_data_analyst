# Settings the host reads at boot (not secret: bucket names, the log group, the registry) and the
# two Run Command documents the deploy role and the operator may use. Secret values are never
# here: scripts/aws/init-secrets.sh writes them as SecureString parameters (docs/runbook.md).

resource "aws_ssm_parameter" "config" {
  for_each = {
    app_bucket    = module.app_bucket.id
    backup_bucket = module.backup_bucket.id
    log_group     = aws_cloudwatch_log_group.containers.name
    registry      = var.registry
  }
  name  = "${local.parameters}/config/${each.key}"
  type  = "String"
  value = each.value
  tags  = local.tags
}

# Deploy a release (docs/runbook.md). initial and deploy install the release's host bundle by
# its recorded image digests (host, backend, frontend, mlflow; the deploy workflow reads them
# from ECR) and run its bootstrap.sh (the first release) or deploy.sh; rollback, recover and
# status run on the host alone, with the committed release's deploy.sh: no tag, no digests, no
# registry and nothing of the GitHub commit the workflow ran from.
resource "aws_ssm_document" "deploy" {
  name            = "${local.prefix}-deploy"
  document_type   = "Command"
  document_format = "JSON"
  tags            = local.tags
  content = jsonencode({
    schemaVersion = "2.2"
    description   = "ADA ${var.name}: deploy, roll back or recover a release (docs/runbook.md)"
    parameters = {
      Mode     = { type = "String", default = "status", allowedValues = ["initial", "deploy", "rollback", "recover", "status"] }
      ImageTag = { type = "String", default = "", allowedPattern = "^(sha-[0-9a-f]{40})?$" }
      Digests  = { type = "String", default = "", allowedPattern = "^(sha256:[0-9a-f]{64}(,sha256:[0-9a-f]{64}){3})?$" }
      DryRun   = { type = "String", default = "no", allowedValues = ["no", "yes"] }
    }
    mainSteps = [{
      action = "aws:runShellScript"
      name   = "deploy"
      inputs = {
        timeoutSeconds = "2400"
        runCommand = [
          "set -eu",
          "flag=''; [ '{{ DryRun }}' = yes ] && flag=--dry-run",
          "case '{{ Mode }}' in",
          "  initial|deploy)",
          "    [ -n '{{ ImageTag }}' ] && [ -n '{{ Digests }}' ] || { echo 'initial and deploy need ImageTag and Digests' >&2; exit 2; }",
          "    /usr/local/sbin/ada-install-bundle '{{ ImageTag }}' '{{ Digests }}' $flag",
          "    # A dry run installs nothing: without the release on the host there is no plan to show yet.",
          "    [ -f /opt/ada/releases/'{{ ImageTag }}'/.installed ] || { echo 'dry run: the release is not on this host; a real run installs it, then runs its script'; exit 0; }",
          "    script=deploy.sh; [ '{{ Mode }}' = initial ] && script=bootstrap.sh",
          "    if [ \"$script\" = deploy.sh ]; then extra='--mode deploy'; else extra=''; fi",
          "    /opt/ada/releases/'{{ ImageTag }}'/bin/$script --tag '{{ ImageTag }}' $extra $flag ;;",
          "  *)",
          "    # The committed release's deploy.sh; with none committed, the journalled first deployment's",
          "    script=/opt/ada/current/bin/deploy.sh",
          "    if [ ! -x \"$script\" ]; then",
          "      to=$(sed -n 's/^to=//p' /var/lib/ada/state/switch 2> /dev/null || true)",
          "      printf '%s\\n' \"$to\" | grep -Eq '^sha-[0-9a-f]{40}$' || { echo 'no release is committed or journalled on this host' >&2; exit 1; }",
          "      script=/opt/ada/releases/$to/bin/deploy.sh",
          "    fi",
          "    sh \"$script\" --mode '{{ Mode }}' $flag ;;",
          "esac",
        ]
      }
    }]
  })
}

# Operations an operator runs without a shell (docs/runbook.md). Nothing else.
resource "aws_ssm_document" "ops" {
  name            = "${local.prefix}-ops"
  document_type   = "Command"
  document_format = "JSON"
  tags            = local.tags
  content = jsonencode({
    schemaVersion = "2.2"
    description   = "ADA ${var.name}: operations (status, backup, lifetime, stack, checks)"
    parameters = {
      Action = { type = "String", allowedValues = ["status", "backup-now", "extend-lifetime", "stop-stack",
      "start-stack", "imds-check", "backup-policy-check"] }
      Hours = { type = "String", default = "2", allowedPattern = "^([1-9]|1[0-9]|2[0-4])$" }
    }
    mainSteps = [{
      action = "aws:runShellScript"
      name   = "ops"
      inputs = {
        timeoutSeconds = "1800"
        runCommand = [
          "set -eu",
          "bin=/opt/ada/current/bin",
          "case '{{ Action }}' in",
          "  status) $bin/deploy.sh --mode status ;;",
          "  backup-now) $bin/ada-backup.sh ;;",
          "  extend-lifetime) /usr/local/sbin/ada-extend '{{ Hours }}' ;;",
          "  stop-stack) $bin/stack.sh stop ;;",
          "  start-stack) $bin/stack.sh up ;;",
          "  imds-check) /usr/local/sbin/ada-imds-guard check",
          "    $bin/imds-probe.sh --tag \"$(sed -n 's/^current=//p' /var/lib/ada/state/release)\" ;;",
          "  backup-policy-check) $bin/backup-policy-check.sh ;;",
          "esac",
        ]
      }
    }]
  })
}
