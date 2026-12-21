# Shared by the owner's Windows operator scripts (ops.ps1, release.ps1, deploy.ps1, host.ps1):
# dot-sourced, never run alone. Every AWS call uses the owner's own `aws login` session.

$ErrorActionPreference = "Continue"  # native commands' stderr is not an error; exit codes are checked
# UTF-8 between PowerShell and the programs it runs. Into a pipe, the AWS CLI writes text in the
# Windows code page and stops at a character it has no code for: a deployment's output stopped
# at "'charmap' codec can't encode character '→'" (exit 255) after the host had succeeded.
# PYTHONUTF8 makes the CLI (Python) write UTF-8; PowerShell then reads it as UTF-8.
$env:PYTHONUTF8 = "1"
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false } catch { }
$AdaRepo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$AdaProfile = if ($env:ADA_AWS_PROFILE) { $env:ADA_AWS_PROFILE } else { "ada" }
$AdaRegion = if ($env:ADA_REGION) { $env:ADA_REGION } else { "eu-north-1" }
$AdaEnvironment = if ($env:ADA_ENVIRONMENT) { $env:ADA_ENVIRONMENT } else { "acceptance" }
$AdaImages = @("host", "backend", "frontend", "mlflow")  # the order of a release's digests

function Stop-Ada([string]$Message) {
    Write-Host "error: $Message" -ForegroundColor Red
    exit 1
}

function Invoke-Aws {
    # aws <args> --profile <p> --region <r>; stdout (trimmed), or stop with the CLI's message.
    $output = & aws @args --profile $AdaProfile --region $AdaRegion
    if ($LASTEXITCODE -ne 0) {
        Stop-Ada "aws $($args[0]) $($args[1]) failed (exit $LASTEXITCODE). If the message says the session expired or is missing: aws login --profile $AdaProfile"
    }
    return (($output | Out-String).Trim())
}

function Invoke-Checked {
    # <exe> <args>: run it, or stop. No declared parameter, so no argument (-e, -f) is taken for one.
    $exe = $args[0]
    $rest = @($args | Select-Object -Skip 1)
    & $exe @rest
    if ($LASTEXITCODE -ne 0) { Stop-Ada "$exe $($rest -join ' ') failed (exit $LASTEXITCODE)" }
}

function Get-AdaRegistry {
    $account = Invoke-Aws sts get-caller-identity --query Account --output text
    if ($account -notmatch '^\d{12}$') { Stop-Ada "no AWS account from the session: aws login --profile $AdaProfile" }
    return "$account.dkr.ecr.$AdaRegion.amazonaws.com"
}

function Get-AdaHead {
    $commit = (& git -C $AdaRepo rev-parse HEAD | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or $commit -notmatch '^[0-9a-f]{40}$') { Stop-Ada "not a git checkout: $AdaRepo" }
    return $commit
}

function Get-AdaDigest([string]$Image, [string]$Tag) {
    # The digest ECR holds for <tag> in ai-data-analyst-<image>, or "" when the tag is not there.
    $digest = Invoke-Aws ecr list-images --repository-name "ai-data-analyst-$Image" --filter tagStatus=TAGGED `
        --query "imageIds[?imageTag=='$Tag'].imageDigest | [0]" --output text
    if ($digest -eq "None" -or $digest -eq "") { return "" }
    if ($digest -notmatch '^sha256:[0-9a-f]{64}$') { Stop-Ada "ai-data-analyst-${Image}: unexpected digest '$digest'" }
    return $digest
}

function Get-AdaInstance {
    # The environment's instance (tags Project=ada, Environment=<environment>): id and state.
    $text = Invoke-Aws ec2 describe-instances `
        --filters "Name=tag:Project,Values=ada" "Name=tag:Environment,Values=$AdaEnvironment" `
        "Name=instance-state-name,Values=pending,running,stopping,stopped" `
        --query "Reservations[].Instances[].[InstanceId,State.Name]" --output text
    $rows = @($text -split "`r?`n" | Where-Object { $_.Trim() })
    if ($rows.Count -eq 0) { Stop-Ada "no $AdaEnvironment instance in $AdaRegion (has Terraform created it?)" }
    if ($rows.Count -gt 1) { Stop-Ada "more than one $AdaEnvironment instance: $($rows -join '; ')" }
    $id, $state = $rows[0] -split "\s+"
    return [pscustomobject]@{ Id = $id; State = $state }
}
